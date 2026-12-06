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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import t3_replay_server as rp

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "frontend" / "t3-map" / "dist"
SHIPPED_DIST = ROOT / "frontend" / "t3-map" / "web"
PRESET_DIRS = (DIST / "presets", SHIPPED_DIST / "presets")
INITIAL_COMPARE = ROOT / "runs" / "compare"
FALLBACK_COMPARE = ROOT / "demo" / "compare"
SHOWCASE_DIR = ROOT / "demo" / "showcase"
SANDBOX_DIR = ROOT / "demo" / "sandbox"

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


# --------------------------------------------------------------------------
# 首页：左 35% 对话舱 + 右 65% 双地图指标舞台
# --------------------------------------------------------------------------
def render_index() -> str:
    """用占位符替换而非 f-string：CSS/JS 里满是花括号，保持原样最省心。"""
    return r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI 场景建模 · 交通仿真与策略可视化平台 | Team SkyBound</title>
<style>
  :root { --ink:#192d31; --sub:#5d7275; --green:#146b60; --green-d:#0e5149;
          --border:#dbe4e3; --paper:#f3f5f4; --gold:#b88336; --warn:#c8641f;
          --card:#ffffff; }
  * { box-sizing:border-box; }
  html, body { height:100%; }
  body { margin:0; background:var(--paper); color:var(--ink);
         font:14px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; }
  header { padding:14px 26px; border-bottom:1px solid var(--border); background:#fff;
           display:flex; align-items:center; gap:14px; }
  .mark { width:34px; height:34px; border-radius:9px; background:var(--green); color:#fff;
          display:grid; place-items:center; font-weight:800; font-size:13px; letter-spacing:1px; }
  .eyebrow { margin:0; color:var(--green); font-size:11px; font-weight:700; letter-spacing:1px; }
  h1 { font-size:19px; margin:1px 0 0; line-height:1.3; }
  .badge { font-size:11px; padding:4px 12px; border-radius:999px;
           background:#eaf4f0; color:var(--green-d); white-space:nowrap; }
  /* 右上角显眼模式切换：实时仿真 / 历史 case 回放 */
  .mode-tabs { margin-left:auto; display:flex; gap:0; border:1px solid var(--green);
               border-radius:9px; overflow:hidden; box-shadow:0 2px 8px #146b6022; }
  .mode-tabs button { border:0; background:#fff; color:var(--green-d); cursor:pointer;
      font-size:13px; font-weight:700; padding:9px 18px; white-space:nowrap;
      transition:background .15s,color .15s; }
  .mode-tabs button + button { border-left:1px solid var(--green); }
  .mode-tabs button:hover { background:#edf5f2; }
  .mode-tabs button.active { background:var(--green); color:#fff; }
  /* 历史 case 列表（仅历史模式显示） */
  .case-list { display:none; padding:12px 16px; border-bottom:1px solid var(--border);
               background:#fbfdfc; }
  body.showcase-mode .case-list { display:block; }
  body.showcase-mode .composer, body.showcase-mode .chips { display:none; }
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
  .layout { display:grid; grid-template-columns:35fr 65fr; height:calc(100vh - 63px); }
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
  .chips { display:flex; flex-wrap:wrap; gap:6px; padding:0 20px 10px; }
  .chips button { font-size:11px; padding:5px 9px; border:1px solid var(--border);
                  background:#fafcfb; color:var(--sub); border-radius:6px; cursor:pointer; }
  .chips button:hover { border-color:var(--green); color:var(--green); }
  .composer { padding:12px 20px; border-top:1px solid var(--border); }
  .composer textarea { width:100%; resize:vertical; min-height:64px; max-height:150px;
      padding:10px 12px; border:1px solid #c7d6d4; border-radius:8px; font:inherit;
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
  .maps { display:grid; grid-template-columns:1fr 1fr; gap:14px; }
  .map-card { background:#fff; border:1px solid var(--border); border-radius:9px;
              overflow:hidden; box-shadow:0 6px 20px #203c3010; }
  .map-card h2 { font-size:13px; margin:0; padding:9px 14px; border-bottom:1px solid var(--border);
                 display:flex; align-items:baseline; gap:8px; }
  .map-card h2 span { color:var(--sub); font-weight:400; font-size:11px; }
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
  /* ---------- 轻量视图：事件与政策沙盘库 / 开源底座与拓展插件 ---------- */
  .view { display:none; padding:24px 30px 40px; min-height:calc(100vh - 63px); }
  body.sandbox-mode .view-sandbox, body.opensource-mode .view-opensource { display:block; }
  body.sandbox-mode .layout, body.opensource-mode .layout { display:none; }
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
    <p class="eyebrow">TEAM SKYBOUND · 交通仿真与策略可视化平台</p>
    <h1>AI 场景建模与策略对比工作台</h1>
  </div>
  <span class="badge">真实 SUMO 双策略仿真 · 一次性完整轨迹</span>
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
      <p class="mode-hint">用自然语言描述流量、公交与施工事件；千问只解析参数，SUMO 配置由后端受控生成。</p>
      <p class="mode-note">历史 case 回放：左侧为当时真实输入的 prompt 原文与参数摘要，右侧双地图播放已存轨迹，不重跑 SUMO。</p>
    </div>
    <div class="case-list" id="caseList">
      <p class="list-title">选择历史 case（点击即回放，无需输入）</p>
      <div id="caseCards">正在加载历史 case…</div>
    </div>
    <div class="messages" id="messages">
      <div class="msg bot">
        <div class="who">场景助手</div>
        <div class="bubble">你好。告诉我实验条件即可，例如「南北 800、东西 500，跑 10 分钟，加一路公交，北进口 150~300 秒占道施工」。
我会用固定随机种子 42 分别跑 <b>感应控制</b> 与 <b>固定配时</b>，右侧双地图立即同步播放新轨迹并给出指标对比。</div>
      </div>
    </div>
    <div class="chips" id="chips">
      <button>创建 2x2 路口，北进口 1600 南进口 600，东进口 1400 西进口 400，跑 600 秒，加公交，北第一个进口 100 到 400 秒占道施工，信号周期 60 秒</button>
      <button>2x2 网格路网，路口间距 250 米，信号周期 60 秒</button>
      <button>南北 600 东西 400，跑 600 秒，加公交</button>
      <button>北进口 150~350 秒占道施工，南北 800 东西 600</button>
      <button>东西 900 南北 500，东进口围挡施工，加默认公交</button>
      <button>只对比固定配时与感应控制，600 秒</button>
    </div>
    <div class="composer">
      <textarea id="prompt" placeholder="描述你想要仿真的场景…">南北 600 东西 400，跑 600 秒，加公交，北进口 200 到 400 秒占道施工</textarea>
      <div class="row">
        <span class="hint">跟驰 / 换道 / 公交发车 / 信号均用 SUMO 默认规则模型 · 支持 2x2 / 3x3 / 4x4 网格 · 地图滚轮缩放、拖动平移</span>
        <button class="send" id="send">生成仿真</button>
      </div>
    </div>
    <details class="trace" id="trace">
      <summary>Agent 调用参数与 SUMO 执行日志</summary>
      <div class="trace-body"><pre id="traceBody">尚未执行仿真。</pre></div>
    </details>
  </section>

  <!-- ============ 右 65%：双地图与指标对比舞台 ============ -->
  <section class="stage">
    <div class="playbar">
      <span class="playbar-label">回放控制</span>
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
      <article class="map-card"><h2>感应控制 <span>actuated · 左路</span></h2>
        <iframe id="leftFrame" src="/map/index.html?api=/left&amp;view=map&amp;v=20261206c"></iframe></article>
      <article class="map-card"><h2>固定配时 <span>static · 右路</span></h2>
        <iframe id="rightFrame" src="/map/index.html?api=/right&amp;view=map&amp;v=20261206c"></iframe></article>
    </div>
    <div class="legend">
      <span><i class="car"></i>车辆</span>
      <span><i class="slow"></i>缓行 / 排队</span>
      <span><i class="signal"></i>信号灯</span>
      <span><i class="wz"></i>🚧 占道施工区（事件时段内显示）</span>
    </div>

    <div class="insight">
      <h3>千问诊断点评 · 基于真实指标</h3>
      <p id="diagnosis">生成仿真后，这里会根据两次真实 SUMO 运行的指标给出约 100 字诊断。</p>
    </div>

    <section class="result">
      <h2>实验结果对比</h2>
      <div id="compare">正在加载内置对比数据…</div>
      <p class="cond" id="cond"></p>
    </section>
  </section>
</div>

<!-- ============ 视图一：事件与政策沙盘库（单页切换，不跳网址） ============ -->
<section class="view view-sandbox">
  <div class="view-head">
    <h2>事件与政策沙盘库</h2>
    <p>四套预设场景基于真实 SUMO 预跑生成，点击卡片即可把完整轨迹载入主工作台流畅回放，无需手动输入、无需重新仿真。</p>
  </div>
  <div class="sandbox-grid" id="sandboxGrid">正在加载沙盘场景…</div>
  <p class="view-note">说明：<b>早高峰</b>与<b>占道施工</b>为同一路网的感应/固定配时双策略对比；<b>新开支路</b>为现状与新路网结构对比（非信号策略）；<b>UAV 巡检</b>复用施工场景并自动打开俯视感知框作功能示意。</p>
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
}
function esc(s) { return String(s).replace(/[&<>]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;"}[c])); }
function fmtArg(v) {
  if (typeof v === "string") return '"' + v + '"';
  if (Array.isArray(v)) return "[" + v.map(fmtArg).join(",") + "]";
  return String(v);
}
function renderDecision(data) {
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
  return '<div class="dhead">已解析场景与事件参数，调用本地 SUMO 规则模型执行同种子双策略仿真</div>' +
         '<div class="tools">' + tools + "</div>" +
         '<div class="concl"><span class="ic">◆</span><div>AI 推演结论：' + hl + "</div></div>";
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

const EXAMPLES = document.querySelectorAll(".chips button");
EXAMPLES.forEach(b => b.addEventListener("click", () => {
  document.getElementById("prompt").value = b.textContent.trim();
}));

// ---------- 历史 case 展示模式（只读已存产物，全程不调用 /api/chat_simulate） ----------
let SHOWCASE_CASES = [];
let currentCaseId = null;

function setMode(mode) {
  const showcase = mode === "showcase";
  const sandbox = mode === "sandbox";
  const opensource = mode === "opensource";
  document.body.classList.toggle("showcase-mode", showcase);
  document.body.classList.toggle("sandbox-mode", sandbox);
  document.body.classList.toggle("opensource-mode", opensource);
  document.getElementById("tab-live").classList.toggle("active", mode === "live");
  document.getElementById("tab-showcase").classList.toggle("active", showcase);
  document.getElementById("tab-sandbox").classList.toggle("active", sandbox);
  document.getElementById("tab-opensource").classList.toggle("active", opensource);
  document.querySelector(".chat-head .mode-hint").style.display = showcase ? "none" : "";
  if (showcase) {
    loadShowcaseIndex();
    setStatus("历史 case 回放 · 请选择左侧案例（不重跑 SUMO）", "");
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
  renderCaseCards();
  // 左侧：把当时真实输入的 prompt 原文 + 参数摘要完整展示给评委
  const box = document.getElementById("messages");
  box.innerHTML =
    '<div class="msg user"><div class="who">我 · 历史 prompt 原文</div><div class="bubble">' +
      esc(c.prompt) + '</div></div>' +
    '<div class="msg bot"><div class="who">场景助手 · 已保存的仿真结果</div><div class="bubble">' +
      '<b>' + esc(c.title) + '</b><br>' + esc(c.summary) +
      '<br>正在回放该 case 已保存的完整轨迹（感应控制 / 固定配时双路），未重跑 SUMO。' +
      '</div></div>';
  // 清空上一条 case / 新仿真残留的诊断点评
  document.getElementById("diagnosis").textContent =
    "本 case 为历史已保存结果，指标见下方对比表（未重跑 SUMO）。";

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
    setStatus("历史 case 回放 · " + c.title + "（未重跑 SUMO）", "");
  } catch (err) {
    setStatus("历史 case 回放失败 · " + err.message, "err");
    return;
  }
  // 指标对比表切到该 case 的真实数据
  try {
    const res = await fetch(withSC(
      "/showcase-data/" + encodeURIComponent(id) + "/compare.json"
    ), {cache:"no-store"});
    if (res.ok) renderCompare(await res.json());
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

async function loadSandbox(id) {
  const c = SANDBOX_CARDS.find(x => x.id === id);
  if (!c) return;
  currentSandboxId = id;
  // 切回主工作台（live 布局）承载回放，不跳转网址
  setMode("live");
  setStatus("沙盘回放载入中 · " + c.title, "busy");
  const replayCard = c.replayCard || c.id;
  try {
    for (const s of (c.sides || [])) {
      const url = "/sandbox/" + encodeURIComponent(replayCard) +
                  "/api/replay/" + encodeURIComponent(s.side);
      const bundle = await (await fetch(withSC(url), {cache:"no-store"})).json();
      if (!bundle || !bundle.frame_count) throw new Error("回放数据为空");
      const frame = s.side === "static" || s.side === "after" ? "rightFrame" : "leftFrame";
      document.getElementById(frame).contentWindow.postMessage({
        source:"skybound-host", action:"loadBundle", bundle:bundle,
        workzone: c.workzone ? bundle.workzone : null
      }, "*");
    }
    // UAV 卡：两张地图都打开俯视感知框
    if (c.uav) postToMaps({action:"drone", value:true});
    // 左侧对话舱同步展示该沙盘的场景说明
    const box = document.getElementById("messages");
    box.innerHTML =
      '<div class="msg user"><div class="who">我 · 沙盘预设</div><div class="bubble">' +
        esc(c.title) + '</div></div>' +
      '<div class="msg bot"><div class="who">场景助手 · 已载入预跑轨迹</div><div class="bubble">' +
        '<b>' + esc(c.subtitle || c.title) + '</b><br>' + esc(c.desc) +
        '<br>双地图正在回放预生成轨迹（' + esc((c.sides || []).map(s => s.label).join(" / ")) +
        '），未重新运行 SUMO。' + (c.uav ? ' 已打开 UAV 俯视感知框。' : '') +
        '</div></div>';
    document.getElementById("diagnosis").textContent =
      "本沙盘为预生成轨迹回放：" + (c.badge || c.title) + "。指标见下方对比表。";
    setStatus("沙盘回放 · " + c.title + "（预生成轨迹，未重跑 SUMO）", "");
  } catch (err) {
    setStatus("沙盘回放失败 · " + err.message, "err");
  }
}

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

async function run() {
  const btn = document.getElementById("send");
  const text = document.getElementById("prompt").value.trim();
  if (!text) return;
  btn.disabled = true;
  addMsg("user", esc(text));
  addMsg("bot", "已解析场景与事件参数，正在调用本地 SUMO 规则模型执行同种子双策略仿真…");
  setStatus("生成中 · 千问解析 → 4 个受控 Skill → 双策略 SUMO", "busy");
  const t0 = performance.now();
  try {
    const resp = await fetch(withSC("/api/chat_simulate"), {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({text: text}),
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) throw new Error(data.error || ("HTTP " + resp.status));

    // 一次性注入两侧完整轨迹 -> iframe 内存播放器立即 60FPS 播放
    const l = document.getElementById("leftFrame");
    const r = document.getElementById("rightFrame");
    l.contentWindow.postMessage({source:"skybound-host", action:"loadBundle",
        bundle: data.cases.actuated, workzone: data.workzone}, "*");
    r.contentWindow.postMessage({source:"skybound-host", action:"loadBundle",
        bundle: data.cases.static, workzone: data.workzone}, "*");

    renderCompare(data.compare);
    document.getElementById("diagnosis").textContent = data.diagnosis;
    renderLog(data);

    const last = document.querySelector("#messages .msg.bot:last-of-type .bubble");
    if (last) { last.classList.add("decision"); last.innerHTML = renderDecision(data); }
    setStatus("新仿真已注入 · 双路同步播放（" + ((performance.now()-t0)/1000).toFixed(1) + " s）", "");
    document.getElementById("trace").open = false;
  } catch (err) {
    const last = document.querySelector("#messages .msg.bot:last-of-type .bubble");
    if (last) last.textContent = "仿真失败：" + err.message;
    setStatus("生成失败 · " + err.message, "err");
  } finally {
    btn.disabled = false;
  }
}
document.getElementById("send").addEventListener("click", run);
document.getElementById("prompt").addEventListener("keydown", e => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) run();
});
</script>
</body>
</html>
"""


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
# HTTP handler
# --------------------------------------------------------------------------
def build_handler():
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
                self._send(200, render_index().encode("utf-8"), STATIC_TYPES[".html"])
                return

            if path in ("/api/health", "/left/api/health", "/right/api/health",
                        "/api/site"):
                self._json({"ok": True, "mode": "chat-studio",
                            "llm": bool(os.environ.get("DASHSCOPE_API_KEY")
                                        or os.environ.get("OPENAI_API_KEY"))})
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
                    self._json({"ok": True,
                                **json.loads(idx.read_text(encoding="utf-8"))})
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
                self._send(200, target.read_bytes(), "application/json; charset=utf-8",
                           encoding="gzip")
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

            import chat_sim
            try:
                with _SIM_LOCK:
                    result = chat_sim.simulate(text)
                with _LATEST_LOCK:
                    globals()["_LATEST"] = result
                self._json(result, compact=True)
            except Exception as exc:
                self._json({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}, status=500)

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
