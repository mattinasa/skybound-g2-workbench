"""研究型多轮实验内核（P1「实验与数据分析」主菜）。

目标
----
让 agent 能接「试 300 / 600 / 900 三个流量，看平均等待从哪个点开始突增」
这类任务：agent 只负责**实验设计**（选哪几个流量点、什么策略、跑多久），
执行走 T5 确定性路径（t5.run_case.run_one，固定种子、同一口径）——
这样多轮实验不会破坏「同参数可复现」这个科研赛道卖点。

产物契约 series.json（schema_version=1，只增不改）
--------------------------------------------------
    schema_version: 1
    params:  scene_id / strategy / duration_s / seed / sweep_var("vph") / values
    rows:   每个流量点一行，字段与 compare.json 的行同口径，外加 vph 与
            result_json / run_dir（仓库相对路径，页面回放直接拼文件名）
    conclusion: finding（趋势与突增点）/ boundary（适用边界）/ metrics_note
    series_json: 本文件的仓库相对路径

旁路产物：同目录 ``series_chart.svg``（零依赖静态折线图，答辩素材）。
它是导出文件，不写进 series.json，契约保持「只增不改」。

结论文案由纯代码规则生成（不调模型、不依赖网络），因此结论本身也可复现：
- 突增拐点需同时满足：相邻等待增量 ≥1.0 s、相对前一点增幅 ≥30%、
  且增量是「加速」（出现在末采样点，或 ≥2× 其他增量）。只满足「最大增量」
  不够——增量递减的平缓上升不是拐点，硬说「进入拥堵区」是过度断言；
- 不满足时如实写「渐变、未见明确拐点」，并给出最大增量点与后续增量；
- 全部相邻增量都 < 0.5 s 时判「未逼近饱和」，不硬凑结论；
- 速度趋势做单调性核对，异常时如实写「非单调」而不是圆场。

用法
----
    # 默认 300/600/900 三个流量点
    python agent/experiment_series.py --scene single_tls

    # 指定流量点与策略
    python agent/experiment_series.py --scene single_tls --vph 300 600 900 --strategy actuated
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from t5.run_case import load_scene, repo_relative, run_one  # noqa: E402

SERIES_SCHEMA_VERSION = 1
DEFAULT_SWEEP = [300.0, 600.0, 900.0]

#: 突增判据（见模块 docstring）
JUMP_MIN_S = 1.0      # 相邻两点等待增量达到这个数才可能是「跳变」
REL_JUMP_MIN = 0.30   # 且相对前一点增幅要达到 30%（排除高基线上的小波动）
FLAT_MAX_S = 0.5      # 全部相邻增量都低于这个数判「未逼近饱和」
MIN_VPH, MAX_VPH = 50.0, 5000.0
MAX_POINTS = 8


# --------------------------------------------------------------------------
# 实验设计：从用户原话解析 sweep 规格
# --------------------------------------------------------------------------
def parse_sweep_values(text: str) -> list[float] | None:
    """从原话里提取用户点名的流量值列表，升序去重；没提到就返回 None。

    只认「数字 + 流量语境」的组合（流量/vph/veh/h/辆...小时/车流），
    避免把「600 秒」当成 600 veh/h。分隔符支持斜杠、顿号、逗号、空格。
    """
    if not text:
        return None
    values: list[float] = []
    kw = r"流量|车流|vph|veh|辆|traffic|demand"
    # 1) 显式成串：300/600/900、300 600 900、300、600、900（±12 字内要有流量语境）
    for m in re.finditer(r"\d+(?:\.\d+)?(?:\s*[/、，,\s]\s*\d+(?:\.\d+)?){1,7}", text):
        if re.search(kw, text[max(0, m.start() - 12) : m.end() + 12], re.I):
            values.extend(float(x) for x in re.findall(r"\d+(?:\.\d+)?", m.group(0)))
    # 2) 散落的「N 流量 / 流量 N / N veh/h / 每小时 N 辆」
    for m in re.finditer(
        r"(?:流量|车流|vph|veh/h)[^\d]{0,6}(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(?:veh/?h|辆\s*/\s*(?:小时|h))",
        text,
        re.I,
    ):
        raw = m.group(1) or m.group(2)
        if raw:
            values.append(float(raw))
    valid = sorted({v for v in values if MIN_VPH <= v <= MAX_VPH})
    if not valid:
        return None
    return valid[:MAX_POINTS]


def parse_strategy(text: str) -> str | None:
    """从原话里识别策略偏好；没提就返回 None（走场景默认）。"""
    if not text:
        return None
    if re.search(r"感应|actuated", text, re.I):
        return "actuated"
    if re.search(r"固定配时|定周期|static", text, re.I):
        return "static"
    return None


def parse_duration(text: str) -> float | None:
    """原话里的时长（秒/分钟），不带单位词的裸数字不认（避免吃掉流量值）。"""
    if not text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(秒|s\b|min|分钟)", text, re.I)
    if not m:
        return None
    value = float(m.group(1))
    if re.search(r"min|分钟", m.group(2), re.I):
        value *= 60
    return value if 60 <= value <= 7200 else None


def normalize_spec(
    params: dict[str, Any] | None = None,
    goal_text: str = "",
    *,
    default_scene: str = "single_tls",
) -> dict[str, Any]:
    """把 planner 参数 / CLI 参数 / 用户原话统一成一份实验规格。

    优先级：显式 params > 原话解析 > 默认值。原话解析失败不报错，
    落回默认流量点并在 note 里说明——多轮实验宁可多跑一个点也别空手而归。
    """
    params = dict(params or {})
    scene_id = str(params.get("scene_id") or "").strip() or default_scene
    load_scene(scene_id)  # 提前失败：未知场景在这里就报，别跑一半才发现

    values = params.get("vph_list") or params.get("values")
    from_text = parse_sweep_values(goal_text)
    if not values and from_text:
        values = from_text
    if not values:
        values = list(DEFAULT_SWEEP)
    values = sorted({float(v) for v in values if MIN_VPH <= float(v) <= MAX_VPH})[:MAX_POINTS]
    if len(values) < 2:
        raise RuntimeError(
            f"多轮实验至少需要 2 个流量点，解析到: {values}（原话: {goal_text!r}）"
        )

    strategy = params.get("strategy") or parse_strategy(goal_text)
    duration = params.get("duration_s") or params.get("duration") or parse_duration(goal_text) or 600.0
    seed = int(params.get("seed") or 42)
    return {
        "scene_id": scene_id,
        "strategy": strategy,  # None = 场景默认（net 自带程序）
        "duration_s": float(duration),
        "seed": seed,
        "sweep_var": "vph",
        "values": values,
    }


# --------------------------------------------------------------------------
# 执行：逐流量点跑 T5 确定性路径
# --------------------------------------------------------------------------
def run_series(
    spec: dict[str, Any],
    out_base: Path | None = None,
    *,
    timeout: int = 600,
    progress_cb: Callable[[int, int, dict[str, Any]], None] | None = None,
    make_chart: bool = True,
) -> dict[str, Any]:
    """按规格逐点执行并汇总。每轮独立目录，失败立即抛出、不产出半截结论。"""
    scene_id = spec["scene_id"]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if out_base is None:
        out_base = ROOT / "runs" / f"series_{scene_id}_{stamp}"
    out_base = Path(out_base).resolve()
    out_base.mkdir(parents=True, exist_ok=True)

    results: list[dict[str, Any]] = []
    total = len(spec["values"])
    for i, vph in enumerate(spec["values"], 1):
        run_dir = out_base / f"vph_{int(vph)}"
        result = run_one(
            scene_id=scene_id,
            vph=float(vph),
            duration=spec["duration_s"],
            seed=spec["seed"],
            strategy=spec["strategy"],
            out_dir=run_dir,
            gui=False,
            timeout=timeout,
        )
        results.append(result)
        if progress_cb:
            progress_cb(i, total, result)

    doc = build_series_document(spec, results, out_base)
    path = out_base / "series.json"
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # 曲线是旁路产物（答辩素材），不写进 series.json 契约，契约保持只增不改
    if make_chart:
        chart = write_series_chart(doc, out_base / "series_chart.svg")
        doc["_chart_path"] = str(chart)
    doc["_out_base"] = str(out_base)
    return doc


# --------------------------------------------------------------------------
# 汇总与结论（纯规则，可复现）
# --------------------------------------------------------------------------
def build_series_document(
    spec: dict[str, Any],
    results: list[dict[str, Any]],
    out_base: Path,
) -> dict[str, Any]:
    rows = []
    for result, vph in zip(results, spec["values"]):
        m = result["metrics"]
        run_dir = Path(result["_out_dir"])
        rows.append(
            {
                "vph": float(vph),
                "strategy": result["meta"]["params"].get("strategy") or "default",
                "mean_speed_ms": m["mean_speed_ms"]["value"],
                "avg_waiting_time_s": m["avg_waiting_time_s"],
                "max_waiting_time_s": m["max_waiting_time_s"],
                "avg_travel_time_s": m["avg_travel_time_s"],
                "avg_time_loss_s": m["avg_time_loss_s"],
                "vehicles_completed": m["vehicles_completed"],
                "completion_rate": m.get("completion_rate"),
                "avg_queue_veh": m.get("avg_queue_veh"),
                "max_queue_veh": m.get("max_queue_veh"),
                "result_json": repo_relative(run_dir / "result.json"),
                "run_dir": repo_relative(run_dir),
            }
        )
    doc = {
        "schema_version": SERIES_SCHEMA_VERSION,
        "params": {
            "scene_id": spec["scene_id"],
            "strategy": spec["strategy"],
            "duration_s": spec["duration_s"],
            "seed": spec["seed"],
            "sweep_var": spec["sweep_var"],
            "values": spec["values"],
        },
        "rows": rows,
        "conclusion": build_conclusion(spec, rows),
        "series_json": repo_relative(out_base / "series.json"),
        "note": "每行是一轮独立 T5 运行（固定种子、同口径）；突增点判据见模块文档，结论由规则生成、可复现。",
    }
    return doc


def build_conclusion(spec: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    waiting = [r["avg_waiting_time_s"] for r in rows]
    speeds = [r["mean_speed_ms"] for r in rows]
    values = [r["vph"] for r in rows]
    diffs = [waiting[i] - waiting[i - 1] for i in range(1, len(waiting))]
    max_delta = max(diffs) if diffs else 0.0
    max_at = diffs.index(max_delta) if diffs else 0   # 该增量发生在 rows[max_at+1]
    prev_waiting = waiting[max_at]                    # 跳变前的基线
    rel_gain = (max_delta / prev_waiting) if prev_waiting > 0 else 0.0
    others = [d for i, d in enumerate(diffs) if i != max_at]
    accelerating = (max_at == len(diffs) - 1) or (
        bool(others) and max_delta >= 2 * max(others)
    )
    is_jump = max_delta >= JUMP_MIN_S and rel_gain >= REL_JUMP_MIN and accelerating

    finding: str
    jump_index: int | None = None
    if is_jump:
        jump_index = max_at + 1
        finding = (
            f"平均等待时间在 vph={values[jump_index]:g} 处出现加速跳变"
            f"（较前一点 +{max_delta:.2f} s / +{rel_gain:.0%}，从 "
            f"{waiting[jump_index - 1]:.2f} 升到 {waiting[jump_index]:.2f} s），"
            f"提示该点附近可能接近饱和区；"
            f"最高流量 vph={values[-1]:g} 时平均等待 {waiting[-1]:.2f} s、"
            f"平均速度 {speeds[-1]:.2f} m/s。"
        )
    elif max(waiting) < FLAT_MAX_S:
        finding = (
            f"采样范围内（vph={values[0]:g}–{values[-1]:g}）平均等待均低于 "
            f"{FLAT_MAX_S:g} s，场景未逼近饱和；要找突增点需向更高流量延伸采样。"
        )
    else:
        # 关键：增量递减/相对增幅不足时，是「渐变」而非「突增」，不硬扣结论。
        finding = (
            f"平均等待随流量由 {waiting[0]:.2f} 升至 {waiting[-1]:.2f} s，"
            f"最大单点增幅 +{max_delta:.2f} s 出现在 vph={values[max_at + 1]:g} 附近"
            f"（相对前一点 +{rel_gain:.0%}）"
        )
        if max_at < len(diffs) - 1:
            finding += f"，但后续增量收窄至 +{diffs[-1]:.2f} s（增量递减）"
        finding += (
            "，未观察到持续加速的饱和拐点；本组实验更接近「渐变」而非「突增」，"
            "若要看拥堵 onset 需向更高流量或更密采样延伸。"
        )

    # 速度趋势核对：只核对方向，不圆场
    speed_trend = "下降" if all(speeds[i] <= speeds[i - 1] for i in range(1, len(speeds))) else "非单调"
    if speed_trend != "下降":
        finding += f" 注意：平均速度随流量变化{speed_trend}，可能与等待时间趋势不同步，建议核对各点完成率。"

    strategy_label = spec.get("strategy") or "场景默认配时"
    boundary = (
        f"以上结论基于：场景 {spec['scene_id']} × {strategy_label} × "
        f"时长 {spec['duration_s']:g} s × 固定种子 {spec['seed']}，"
        "仅在这些条件下成立；换策略、换路网或换种子需重跑；"
        "流量采样点之间未插值，最高点之外的趋势未验证。"
    )
    return {
        "finding": finding,
        "jump_vph": values[jump_index] if jump_index is not None else None,
        "jump_delta_s": round(max(diffs), 2) if jump_index is not None else None,
        "speed_trend": speed_trend,
        "boundary": boundary,
        "metrics_note": (
            "指标口径与 result.json/compare.json 一致：平均速度=ΣrouteLength/Σduration；"
            "排队=进口道 queue.xml 按 7.5 m/辆折算。"
        ),
    }


# --------------------------------------------------------------------------
# 曲线导出（零依赖 SVG，答辩素材；不改 series.json 契约）
# --------------------------------------------------------------------------
def render_series_svg(doc: dict[str, Any]) -> str:
    """把 rows 画成上下两张折线图（平均等待 s / 平均排队辆），共用 vph 横轴。

    用两张独立量程的图而不是把两条曲线塞进一张——指标量纲不同，硬归一化
    会让评委误以为两者可直接比较。纯字符串拼装，不需要 matplotlib。
    """
    rows = doc["rows"]
    p = doc["params"]
    W, H = 760, 460
    left, right, top = 76, 34, 78
    plot_w = W - left - right
    panel_h, gap = 132, 58
    x0, x1 = left, left + plot_w
    y1_top, y1_bot = top, top + panel_h
    y2_top, y2_bot = top + panel_h + gap, top + 2 * panel_h + gap

    vphs = [r["vph"] for r in rows]
    vmin, vmax = min(vphs), max(vphs)
    span = (vmax - vmin) or 1.0

    def xs(v: float) -> float:
        return x0 + (v - vmin) / span * plot_w

    def ys(val: float, vmax_val: float, ytop: float, ybot: float) -> float:
        top_val = (vmax_val or 1.0) * 1.2
        return ybot - min(val, top_val) / top_val * (ybot - ytop)

    def panel(ytop: float, ybot: float, key: str, title: str, color: str, unit: str):
        vals = [r.get(key) for r in rows]
        valid = [v for v in vals if v is not None]
        peak = max(valid) if valid else 1.0
        out = [
            f'<text x="{left}" y="{ytop - 12}" font-size="13" fill="#374151" '
            f'font-family="sans-serif">{title}（{unit}）</text>',
            f'<line x1="{x0}" y1="{ybot}" x2="{x1}" y2="{ybot}" stroke="#9ca3af" stroke-width="1"/>',
            f'<line x1="{x0}" y1="{ytop}" x2="{x0}" y2="{ybot}" stroke="#9ca3af" stroke-width="1"/>',
            f'<text x="{x0 - 8}" y="{ybot + 4}" text-anchor="end" font-size="11" fill="#6b7280">0</text>',
            f'<text x="{x0 - 8}" y="{ytop + 4}" text-anchor="end" font-size="11" fill="#6b7280">{peak * 1.2:.1f}</text>',
        ]
        pts = []
        for r, v in zip(rows, vals):
            if v is None:
                continue
            px, py = xs(r["vph"]), ys(v, peak, ytop, ybot)
            pts.append(f"{px:.1f},{py:.1f}")
        if len(pts) >= 2:
            out.append(
                f'<polyline points="{" ".join(pts)}" fill="none" stroke="{color}" stroke-width="2.5"/>'
            )
        for r, v in zip(rows, vals):
            px = xs(r["vph"])
            out.append(
                f'<text x="{px:.1f}" y="{ybot + 20}" text-anchor="middle" font-size="11" '
                f'fill="#6b7280" font-family="sans-serif">{r["vph"]:g}</text>'
            )
            if v is None:
                out.append(
                    f'<text x="{px:.1f}" y="{(ytop + ybot) / 2:.1f}" text-anchor="middle" '
                    f'font-size="11" fill="#9ca3af">—</text>'
                )
                continue
            py = ys(v, peak, ytop, ybot)
            out.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="4" fill="{color}"/>')
            out.append(
                f'<text x="{px:.1f}" y="{py - 10:.1f}" text-anchor="middle" font-size="11" '
                f'fill="#111827" font-family="sans-serif">{v:.2f}</text>'
            )
        return out

    strategy = p.get("strategy") or "默认配时"
    title = f"多轮流量实验 · {p['scene_id']} × {strategy} × {p['duration_s']:g}s × seed{p['seed']}"
    finding = str(doc.get("conclusion", {}).get("finding") or "")
    # 结论文案可能很长，按 42 字折行，最多 3 行，避免撑出画布
    lines = [finding[i : i + 42] for i in range(0, len(finding), 42)][:3]
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}">',
        f'<rect width="{W}" height="{H}" fill="#ffffff"/>',
        f'<text x="{left}" y="34" font-size="17" font-weight="bold" fill="#111827" '
        f'font-family="sans-serif">{title}</text>',
        f'<text x="{left}" y="54" font-size="12" fill="#6b7280" font-family="sans-serif">'
        f'横轴：全网流量 veh/h　｜　每张图独立量程，只比趋势不比数值</text>',
    ]
    parts += panel(y1_top, y1_bot, "avg_waiting_time_s", "平均等待时间", "#2563eb", "s")
    parts += panel(y2_top, y2_bot, "avg_queue_veh", "平均排队", "#dc2626", "辆")
    parts.append(
        f'<text x="{left}" y="{H - 78}" font-size="12" fill="#374151" font-family="sans-serif">'
        f'结论：{lines[0] if lines else ""}</text>'
    )
    for i, extra in enumerate(lines[1:], start=1):
        parts.append(
            f'<text x="{left}" y="{H - 78 + 18 * i}" font-size="12" '
            f'fill="#374151" font-family="sans-serif">　　　{extra}</text>'
        )
    boundary = str(doc.get("conclusion", {}).get("boundary") or "")
    parts.append(
        f'<text x="{left}" y="{H - 16}" font-size="10" fill="#9ca3af" font-family="sans-serif">'
        f'{boundary[:96]}</text>'
    )
    parts.append("</svg>")
    return "\n".join(parts)


def write_series_chart(doc: dict[str, Any], path: Path) -> Path:
    path = Path(path)
    path.write_text(render_series_svg(doc), encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# 展示与入口
# --------------------------------------------------------------------------
def print_series(doc: dict[str, Any]) -> None:
    rows = doc["rows"]
    print()
    print("=" * 88)
    print(
        f"  多轮实验  场景 {doc['params']['scene_id']} × 策略 {doc['params']['strategy'] or '默认'}"
        f" × {doc['params']['duration_s']:g}s × 种子 {doc['params']['seed']}"
    )
    print("=" * 88)
    head = f"  {'vph':>8}{'均速m/s':>10}{'平均等待s':>12}{'平均行程s':>12}{'完成车辆':>10}{'平均排队辆':>12}{'峰值排队辆':>12}"
    print(head)
    print("-" * 88)
    for r in rows:
        qa = "—" if r.get("avg_queue_veh") is None else f"{r['avg_queue_veh']:.2f}"
        qm = "—" if r.get("max_queue_veh") is None else f"{r['max_queue_veh']:.2f}"
        print(
            f"  {r['vph']:>8g}{r['mean_speed_ms']:>10.3f}{r['avg_waiting_time_s']:>12.2f}"
            f"{r['avg_travel_time_s']:>12.2f}{r['vehicles_completed']:>10d}{qa:>12}{qm:>12}"
        )
    print("-" * 88)
    c = doc["conclusion"]
    print(f"  结论  {c['finding']}")
    print(f"  边界  {c['boundary']}")
    print(f"  文件  {doc.get('series_json', '')}")
    if doc.get("_chart_path"):
        print(f"  曲线  {repo_relative(doc['_chart_path'])}")
    print("=" * 88)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="多轮流量实验：逐点跑 T5 并汇总为 series.json")
    parser.add_argument("--scene", default="single_tls", help="场景 id（见 scenes/index.json）")
    parser.add_argument("--vph", nargs="+", type=float, default=None, help="流量点列表，如 300 600 900")
    parser.add_argument("--duration", type=float, default=None, help="每轮仿真时长 秒")
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--strategy", default=None, help="信号策略 id（static / actuated）")
    parser.add_argument("--goal", default="", help="用户原话（可选，用于解析流量点/策略/时长）")
    parser.add_argument("--out", default=None, help="输出根目录（默认 runs/series_<scene>_<时间戳>）")
    parser.add_argument("--no-chart", action="store_true", help="不生成 series_chart.svg")
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args(argv)

    try:
        spec = normalize_spec(
            {
                "scene_id": args.scene,
                "vph_list": args.vph,
                "duration_s": args.duration,
                "seed": args.seed,
                "strategy": args.strategy,
            },
            args.goal,
        )
        doc = run_series(
            spec, Path(args.out) if args.out else None,
            timeout=args.timeout, make_chart=not args.no_chart,
        )
        print_series(doc)
        return 0
    except (RuntimeError, FileNotFoundError) as exc:
        print(f"\n多轮实验失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
