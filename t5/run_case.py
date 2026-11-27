"""T5 运行入口：跑一个场景，产出标准 result.json。

这是 V1「三种输入 → 同一套仿真与展示流程」里 T5 负责的那一段：
    场景包 + 参数（流量/时长/策略） → 真实 SUMO 仿真 → 指标 → result.json

刻意不经过 MCP / LLM：命令行直接调用 sumo 与 duarouter，
这样前端（T4）、地图（T3）、对话链路都能复用同一条执行路径。

用法
----
    # 跑默认参数（读场景包里声明的 vph / duration）
    python t5/run_case.py --scene single_tls

    # 指定流量与时长
    python t5/run_case.py --scene single_tls --vph 600 --duration 600

    # 换信号策略（场景包内声明了 static / actuated 两种）
    python t5/run_case.py --scene single_tls --strategy actuated

    # 一次跑两种策略并出对比（V1「两种规则策略对比」验收项）
    python t5/run_case.py --scene single_tls --compare

产物（默认写在 runs/t5_<scene>_<时间戳>/）
    trips.trips.xml     生成的出行需求
    routes.rou.xml      duarouter 算出的路径
    sim.sumocfg         本次运行的配置（二组自己写，不用一组交付的 cfg）
    tripinfo.xml        每辆车的结果
    summary.xml         每秒汇总
    edgedata.xml        每条边的流量与密度
    result.json         ← 指标出口，前端只读这个
    sumo.log            仿真日志
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
SCENES_INDEX = ROOT / "scenes" / "index.json"

# 允许直接 `python t5/run_case.py` 时也能 import 到 t5.metrics
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from t5.metrics import compute_result  # noqa: E402

#: 对向直行配对：入口在东 → 出口在西。8 向都认，斜向（如 东北↔西南）也能配上。
OPPOSITE = {
    "东": "西", "西": "东", "南": "北", "北": "南",
    "东北": "西南", "西南": "东北", "西北": "东南", "东南": "西北",
    "east": "west", "west": "east", "south": "north", "north": "south",
    "northeast": "southwest", "southwest": "northeast",
    "northwest": "southeast", "southeast": "northwest",
}


# --------------------------------------------------------------------------
# 环境
# --------------------------------------------------------------------------
def find_sumo_tools() -> tuple[Path, Path, Path]:
    """返回 (sumo, duarouter, sumo_home)。优先用 tools/find_sumo.py 的探测结果。"""
    home: Path | None = None
    try:
        tools_dir = str(ROOT / "tools")
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        from find_sumo import find_sumo_home  # type: ignore

        home = find_sumo_home()
    except Exception:
        home = None

    if home is None:
        raw = os.environ.get("SUMO_HOME")
        if raw and Path(raw).is_dir():
            home = Path(raw)

    bin_dir = (home / "bin") if home else None

    def _resolve(name: str) -> Path:
        if bin_dir is not None:
            for suffix in (".exe", ""):
                candidate = bin_dir / f"{name}{suffix}"
                if candidate.is_file():
                    return candidate
        found = shutil.which(name)
        if found:
            return Path(found)
        raise RuntimeError(
            f"找不到可执行文件 {name}。请安装 SUMO 并设置 SUMO_HOME，"
            "或运行 python team_doctor.py 体检环境。"
        )

    return _resolve("sumo"), _resolve("duarouter"), (home or Path())


# --------------------------------------------------------------------------
# 场景
# --------------------------------------------------------------------------
def load_scene(scene_id: str) -> dict[str, Any]:
    if not SCENES_INDEX.is_file():
        raise RuntimeError(f"缺少场景索引: {SCENES_INDEX}")
    index = json.loads(SCENES_INDEX.read_text(encoding="utf-8"))
    entries = index if isinstance(index, list) else index.get("scenes", [])
    for entry in entries:
        if str(entry.get("id")) == scene_id:
            scene_file = entry.get("scene")
            if scene_file and (ROOT / scene_file).is_file():
                detail = json.loads((ROOT / scene_file).read_text(encoding="utf-8"))
                # 索引里的路径是权威，场景包里可能只有相对文件名
                detail.setdefault("id", scene_id)
                detail["_index_entry"] = entry
                return detail
            return {**entry, "_index_entry": entry}
    available = ", ".join(str(e.get("id")) for e in entries)
    raise RuntimeError(f"未知场景 '{scene_id}'。可用: {available}")


def _abs(rel: str | None) -> Path | None:
    if not rel:
        return None
    path = Path(rel)
    return path if path.is_absolute() else (ROOT / path)


def pair_demand(scene: dict[str, Any]) -> list[tuple[str, str]]:
    """把入口边和出口边配成「直行通过」的 OD 对。

    网格路网的边没有 name 属性，只能用 side（东/南/西/北）配对，
    这是之前踩过的坑：按街道名匹配会得到 0 条。
    """
    entries = scene.get("entry_edges") or []
    exits = scene.get("exit_edges") or []
    if not entries or not exits:
        raise RuntimeError("场景包缺少 entry_edges / exit_edges，无法生成需求。")

    pairs: list[tuple[str, str]] = []
    degraded: list[str] = []
    for entry in entries:
        side = (entry.get("side") or "").strip()
        target = OPPOSITE.get(side)
        match = next((e for e in exits if (e.get("side") or "").strip() == target), None)
        if match is None:
            # 退化：对向出口不存在就用第一个出口，保证一定有需求。
            # 但绝不能悄悄退化——那会让"两种策略对比"看起来在跑，实际车全挤一个方向。
            # 只有一个出口时谈不上退化（没得选），不告警。
            match = exits[0]
            if len(exits) > 1:
                degraded.append(f"{entry['id']}(side={side or '∅'} → {match['id']})")
        pairs.append((entry["id"], match["id"]))
    if degraded:
        print(f"⚠️ 需求配对退化 {len(degraded)}/{len(entries)} 条（对向出口没配上，全部打到第一个出口）：")
        for item in degraded:
            print(f"     {item}")
        print("     多半是 scene.json 的 side 与路网几何不符，"
              "跑 `python tools/derive_sides.py --check` 核对。")
    return pairs


# --------------------------------------------------------------------------
# 需求与配置
# --------------------------------------------------------------------------
def write_trips(
    pairs: list[tuple[str, str]],
    vph: float,
    duration: float,
    seed: int,
    out_path: Path,
    max_speed: float = 13.89,
) -> Path:
    """写 trips 文件。vph 是**全网总流量**，均分到每个入口。"""
    per_approach = vph / max(1, len(pairs))
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<routes>",
        f'    <vType id="car" vClass="passenger" length="5.0" minGap="2.5" '
        f'maxSpeed="{max_speed}" accel="2.6" decel="4.5" sigma="0.5"/>',
    ]
    for index, (src, dst) in enumerate(pairs, 1):
        # 用 vehsPerHour 让 SUMO 自己按指数分布发车，语义比 number 更直观
        lines.append(
            f'    <flow id="f{index}_{src}_{dst}" type="car" begin="0" end="{duration:g}" '
            f'vehsPerHour="{per_approach:g}" from="{src}" to="{dst}" '
            f'departLane="best" departSpeed="max"/>'
        )
    lines.append("</routes>")
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def run_duarouter(duarouter: Path, net: Path, trips: Path, out: Path, seed: int) -> None:
    # 全部用绝对路径：cwd 设成运行目录后，相对路径会被二次解析导致找不到文件
    net = net.resolve()
    trips = trips.resolve()
    out = out.resolve()
    cmd = [
        str(duarouter),
        "--net-file", str(net),
        "--route-files", str(trips),
        "--output-file", str(out),
        "--seed", str(seed),
        "--no-step-log",
        "true",
        "--ignore-errors",
        "false",
    ]
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        stdin=subprocess.DEVNULL, cwd=str(out.parent), timeout=180,
    )
    if proc.returncode != 0 or not out.is_file():
        raise RuntimeError(
            "duarouter 失败（通常是入口/出口边连不通）：\n"
            f"{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}"
        )


def tls_ids_in_net(net: Path) -> list[str]:
    """路网里声明的信号灯 id。

    地图回放需要每一秒的信号状态，而 fcd 只记车辆位置，不含信号，
    所以要在 additional 里挂 SaveTLSStates 把状态单独导出来。
    """
    try:
        root = ET.parse(net).getroot()
    except (ET.ParseError, OSError):
        return []
    return [tl.get("id") for tl in root.findall("tlLogic") if tl.get("id")]


def write_tls_dump(cfg_dir: Path, tls_ids: list[str]) -> Path | None:
    """生成一个只负责导出信号状态的小 additional 文件。"""
    if not tls_ids:
        return None
    events = "\n".join(
        f'    <timedEvent type="SaveTLSStates" source="{tid}" dest="tls_states.xml"/>'
        for tid in tls_ids
    )
    path = cfg_dir / "tls_dump.add.xml"
    path.write_text(
        f'<?xml version="1.0" encoding="UTF-8"?>\n<additional>\n{events}\n</additional>\n',
        encoding="utf-8",
    )
    return path


def write_cfg(
    cfg_path: Path,
    net: Path,
    routes: Path,
    duration: float,
    strategy_file: Path | None = None,
    extra_additional: Path | None = None,
) -> Path:
    """二组自己的 cfg。

    不用第一组交付的 cfg，原因：他们的 cfg 只输出 summary，缺 tripinfo-output，
    而验收指标要从 tripinfo 算。

    除指标外，这里还固定导出三项供地图回放与排队分析（同源）：
        fcd.xml          每步每辆车的 x/y/angle/speed
        tls_states.xml   每步每个信号灯的 state
        queue.xml        每步每条车道的排队长度
    它们都只是输出，不改变车辆运动，因此不会污染指标。
    """
    additional_names = [
        p.name for p in (strategy_file, extra_additional) if p is not None
    ]
    additional = (
        f'\n        <additional-files value="{",".join(additional_names)}"/>'
        if additional_names
        else ""
    )
    cfg = f"""<?xml version="1.0" encoding="UTF-8"?>
<configuration>
    <input>
        <net-file value="{net.name}"/>
        <route-files value="{routes.name}"/>{additional}
    </input>
    <time>
        <begin value="0"/>
        <end value="{duration:g}"/>
    </time>
    <output>
        <tripinfo-output value="tripinfo.xml"/>
        <summary-output value="summary.xml"/>
        <edgedata-output value="edgedata.xml"/>
        <fcd-output value="fcd.xml"/>
        <queue-output value="queue.xml"/>
    </output>
    <processing>
        <time-to-teleport value="300"/>
    </processing>
    <report>
        <no-step-log value="true"/>
        <duration-log.statistics value="true"/>
    </report>
</configuration>
"""
    cfg_path.write_text(cfg, encoding="utf-8")
    return cfg_path


def run_sumo(sumo: Path, cfg: Path, duration: float, gui: bool, timeout: int) -> dict[str, Any]:
    cmd = [str(sumo), "-c", cfg.name, "--end", str(int(duration)), "--no-step-log", "true"]
    if not gui:
        cmd.append("--no-warnings")
    started = time.time()
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        stdin=subprocess.DEVNULL, cwd=str(cfg.parent), timeout=timeout,
    )
    elapsed = time.time() - started
    log = (proc.stdout or "") + (proc.stderr or "")
    (cfg.parent / "sumo.log").write_text(log, encoding="utf-8")
    if proc.returncode != 0:
        raise RuntimeError(f"sumo 退出码 {proc.returncode}：\n{log[-2000:]}")
    return {"wall_time_s": round(elapsed, 2), "returncode": proc.returncode}


# --------------------------------------------------------------------------
# 单次运行
# --------------------------------------------------------------------------
def run_one(
    scene_id: str,
    vph: float | None,
    duration: float | None,
    seed: int | None,
    strategy: str | None,
    out_dir: Path | None,
    gui: bool = False,
    timeout: int = 600,
) -> dict[str, Any]:
    scene = load_scene(scene_id)
    entry = scene.get("_index_entry", {})
    defaults = scene.get("default_params", {}) or {}
    route_defaults = defaults.get("routes", {}) or {}
    run_defaults = defaults.get("run", {}) or {}

    vph = float(vph if vph is not None else entry.get("default_params", {}).get("routes", {}).get("vph", route_defaults.get("vph", 600)))
    duration = float(duration if duration is not None else run_defaults.get("duration_s", 600))
    seed = int(seed if seed is not None else route_defaults.get("seed", 42))

    net = _abs(entry.get("net") or scene.get("net"))
    if net is None or not net.is_file():
        raise RuntimeError(f"场景 {scene_id} 的 net 文件不存在: {net}")

    # 策略文件：场景包里声明了 strategies 才能用
    strategy_file: Path | None = None
    strategies = (scene.get("tls") or {}).get("strategies") or []
    if strategy:
        found = next((s for s in strategies if s.get("id") == strategy), None)
        if found is None:
            available = ", ".join(s.get("id") for s in strategies) or "（该场景无信号策略）"
            raise RuntimeError(f"未知策略 '{strategy}'。可用: {available}")
        strategy_file = net.parent / found["file"]
        if not strategy_file.is_file():
            raise RuntimeError(f"策略文件缺失: {strategy_file}")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if out_dir is None:
        tag = f"{scene_id}_{strategy}" if strategy else scene_id
        out_dir = ROOT / "runs" / f"t5_{tag}_{stamp}"
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    sumo, duarouter, sumo_home = find_sumo_tools()

    # 1) 需求
    pairs = pair_demand(scene)
    trips = write_trips(pairs, vph, duration, seed, out_dir / "trips.trips.xml")
    # 2) 路径
    run_duarouter(duarouter, net, trips, out_dir / "routes.rou.xml", seed)
    routes = out_dir / "routes.rou.xml"
    # 3) 配置（net 通过软链/复制放到运行目录，SUMO 用相对路径）
    local_net = out_dir / net.name
    if not local_net.exists():
        shutil.copy2(net, local_net)
    if strategy_file is not None:
        shutil.copy2(strategy_file, out_dir / strategy_file.name)
    # 信号状态单独导出：fcd 只记车辆，不带灯色，地图回放两者都要
    tls_dump = write_tls_dump(out_dir, tls_ids_in_net(local_net))
    cfg = write_cfg(
        out_dir / "sim.sumocfg", local_net, routes, duration, strategy_file, tls_dump
    )
    # 4) 运行
    timing = run_sumo(sumo, cfg, duration, gui, timeout)
    # 5) 指标（排队只算进口道：车在路口等灯才算排队，出口与远处路段不算）
    queue_file = out_dir / "queue.xml"
    result = compute_result(
        tripinfo_path=str(out_dir / "tripinfo.xml"),
        summary_path=str(out_dir / "summary.xml") if (out_dir / "summary.xml").is_file() else None,
        edgedata_path=str(out_dir / "edgedata.xml") if (out_dir / "edgedata.xml").is_file() else None,
        queue_path=str(queue_file) if queue_file.is_file() else None,
        approach_edges=[src for src, _ in pairs],
        duration_s=duration,
        meta={
            "scene_id": scene_id,
            "scene_name": scene.get("name"),
            "params": {
                "vph": vph,
                "vph_per_approach": round(vph / max(1, len(pairs)), 1),
                "approaches": len(pairs),
                "od_pairs": [f"{a}->{b}" for a, b in pairs],
                "duration_s": duration,
                "seed": seed,
                "strategy": strategy,
            },
            "engine": {
                "sumo_home": str(sumo_home),
                "wall_time_s": timing["wall_time_s"],
            },
            "finished_at": datetime.now().isoformat(timespec="seconds"),
        },
    )
    (out_dir / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    result["_out_dir"] = str(out_dir)
    return result


# --------------------------------------------------------------------------
# 输出
# --------------------------------------------------------------------------
def print_summary(result: dict[str, Any], label: str = "") -> None:
    m = result["metrics"]
    p = result["meta"]["params"]
    speed = m["mean_speed_ms"]
    print()
    print("=" * 66)
    print(f"  {label or result['meta'].get('scene_name', '')}")
    print("=" * 66)
    print(f"  场景      {result['meta'].get('scene_id')}   策略 {p.get('strategy') or '默认'}")
    print(f"  需求      {p['vph']:g} veh/h 总量 → 每进口 {p['vph_per_approach']:g} veh/h（{p['approaches']} 个）")
    print(f"  时长      {p['duration_s']:g} s   种子 {p['seed']}")
    print(f"  输出      {result.get('_out_dir', '')}")
    print("-" * 66)
    print(f"  平均速度  {speed['value']:.3f} m/s  ({speed['kmh']:.2f} km/h)   ← {speed['method']}")
    alt = speed.get("alternatives", {})
    spread = result["diagnostics"]["speed_method_spread"].get("spread_pct")
    print(f"    对照1   mean_of_ratios        {alt.get('mean_of_ratios')}")
    print(f"    对照2   summary 最后一行      {alt.get('summary_last_row')}   （一组口径，有偏，勿用于验收）")
    if spread is not None:
        flag = "⚠ 差异偏大，必须写明口径" if spread >= 2 else "两口径接近"
        print(f"    口径差异 {spread:.2f}%   {flag}")
    print(f"  平均等待  {m['avg_waiting_time_s']} s   最长 {m['max_waiting_time_s']} s   停驶占比 {m['halted_share']:.1%}")
    print(f"  平均行程  {m['avg_travel_time_s']} s   时间损失 {m['avg_time_loss_s']} s")
    inserted = m.get("vehicles_inserted")
    if inserted:
        print(
            f"  需求完成  发车 {inserted} → 到达 {m['vehicles_completed']} 辆"
            f"   完成率 {m['completion_rate']:.1%}   仍在场 {m.get('vehicles_running_at_end')}"
        )
    print(f"  通行能力  折算 {m['throughput_vph']} veh/h")
    print("=" * 66)


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="跑一个 SUMO 场景并输出 result.json")
    parser.add_argument("--scene", default="single_tls", help="场景 id（见 scenes/index.json）")
    parser.add_argument("--vph", type=float, default=None, help="全网总流量 veh/h（默认读场景包）")
    parser.add_argument("--duration", type=float, default=None, help="仿真时长 秒（默认读场景包）")
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--strategy", default=None, help="信号策略 id（static / actuated）")
    parser.add_argument("--compare", action="store_true", help="依次跑场景声明的全部策略并对比")
    parser.add_argument("--out", default=None, help="输出目录")
    parser.add_argument("--gui", action="store_true", help="弹出 SUMO GUI")
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args(argv)

    try:
        if args.compare:
            scene = load_scene(args.scene)
            strategies = [s.get("id") for s in (scene.get("tls") or {}).get("strategies") or []]
            if len(strategies) < 2:
                print(f"场景 {args.scene} 声明的策略少于 2 个，无法对比。", file=sys.stderr)
                return 2
            runs: list[dict[str, Any]] = []
            base = Path(args.out) if args.out else (ROOT / "runs" / "compare")
            base.mkdir(parents=True, exist_ok=True)
            for name in strategies:
                result = run_one(args.scene, args.vph, args.duration, args.seed, name, base / name, args.gui, args.timeout)
                runs.append(result)
                print_summary(result, f"策略 {name}")
            comparison = build_comparison(runs)
            (base / "compare.json").write_text(
                json.dumps(comparison, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print_comparison(comparison)
            print(f"\n对比结果: {base / 'compare.json'}")
            return 0

        result = run_one(
            args.scene, args.vph, args.duration, args.seed, args.strategy,
            Path(args.out) if args.out else None, args.gui, args.timeout,
        )
        print_summary(result)
        print(f"\nresult.json: {Path(result['_out_dir']) / 'result.json'}")
        return 0

    except (RuntimeError, FileNotFoundError) as exc:
        print(f"\n运行失败：{exc}", file=sys.stderr)
        return 1


def repo_relative(path: str | Path) -> str:
    """把产物路径写成**仓库相对路径**（正斜杠），换台机器也能对上号。

    对比表要入库/发给别人看，里面写 ``C:\\Users\\13025\\...`` 就废了。
    落在仓库外的（测试用的临时目录）才退回绝对路径。
    """
    resolved = Path(path).resolve()
    try:
        return resolved.relative_to(ROOT).as_posix()
    except ValueError:
        return str(resolved)


def build_comparison(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """把多次运行拉平成一张对比表（V1「两种规则策略对比」验收项）。

    字段契约（只增不改，schema_version 固定 1）：
        strategy / mean_speed_ms / avg_waiting_time_s / max_waiting_time_s /
        avg_travel_time_s / avg_time_loss_s / vehicles_completed
        delta_vs_first{mean_speed_ms_pct, avg_waiting_time_s_pct, avg_travel_time_s_pct}
        avg_queue_veh / max_queue_veh / run_dir / result_json
    ``result_json`` 与 ``run_dir`` 都是仓库相对路径；``run_dir`` 是本策略
    全套产物的目录（result.json / fcd / tls_states / tripinfo / summary /
    edgedata / sim.sumocfg 都在里面），页面要回放直接拼文件名即可。
    """
    rows = []
    for run in runs:
        m = run["metrics"]
        run_dir = Path(run["_out_dir"])
        rows.append(
            {
                "strategy": run["meta"]["params"].get("strategy") or "default",
                "mean_speed_ms": m["mean_speed_ms"]["value"],
                "avg_waiting_time_s": m["avg_waiting_time_s"],
                "max_waiting_time_s": m["max_waiting_time_s"],
                "avg_travel_time_s": m["avg_travel_time_s"],
                "avg_time_loss_s": m["avg_time_loss_s"],
                "vehicles_completed": m["vehicles_completed"],
                # 排队：来自 queue.xml，只统计进口道，车数按 7.5 m/辆折算。
                # 老产物没有这一项时给 None，页面显示“—”即可，不能编 0。
                "avg_queue_veh": m.get("avg_queue_veh"),
                "max_queue_veh": m.get("max_queue_veh"),
                "result_json": repo_relative(run_dir / "result.json"),
                "run_dir": repo_relative(run_dir),
            }
        )
    baseline = rows[0]
    for row in rows[1:]:
        row["delta_vs_first"] = {
            "mean_speed_ms_pct": _pct(row["mean_speed_ms"], baseline["mean_speed_ms"]),
            "avg_waiting_time_s_pct": _pct(row["avg_waiting_time_s"], baseline["avg_waiting_time_s"]),
            "avg_travel_time_s_pct": _pct(row["avg_travel_time_s"], baseline["avg_travel_time_s"]),
        }
    params = dict(runs[0]["meta"].get("params") or {})
    # 场景 id 让页面能显示"同一条件：场景 X × 600 veh/h × 600 s"，属于只增字段
    params.setdefault("scene_id", runs[0]["meta"].get("scene_id"))
    return {
        "schema_version": 1,
        "params": params,
        "baseline": baseline["strategy"],
        "rows": rows,
        "note": "百分比为相对第一个策略的变化；等待时间下降、速度上升即为改善。",
    }


def _pct(value: float, base: float) -> float | None:
    if not base:
        return None
    return round((value - base) / base * 100, 2)


def print_comparison(comparison: dict[str, Any]) -> None:
    rows = comparison["rows"]
    print()
    print("=" * 102)
    print("  策略对比（基准：%s）" % comparison["baseline"])
    print("=" * 102)
    head = f"  {'策略':<12}{'均速m/s':>10}{'平均等待s':>12}{'平均行程s':>12}{'时间损失s':>12}{'完成车辆':>10}{'平均排队辆':>12}{'峰值排队辆':>12}"
    print(head)
    print("-" * 102)
    for row in rows:
        queue_avg = "—" if row.get("avg_queue_veh") is None else f"{row['avg_queue_veh']:.2f}"
        queue_max = "—" if row.get("max_queue_veh") is None else f"{row['max_queue_veh']:.2f}"
        print(
            f"  {row['strategy']:<12}{row['mean_speed_ms']:>10.3f}{row['avg_waiting_time_s']:>12.2f}"
            f"{row['avg_travel_time_s']:>12.2f}{row['avg_time_loss_s']:>12.2f}{row['vehicles_completed']:>10d}"
            f"{queue_avg:>12}{queue_max:>12}"
        )
    print("-" * 102)
    for row in rows[1:]:
        delta = row.get("delta_vs_first", {})
        print(
            f"  {row['strategy']} 相对基准：速度 {delta['mean_speed_ms_pct']:+.2f}%  "
            f"等待 {delta['avg_waiting_time_s_pct']:+.2f}%  行程时间 {delta['avg_travel_time_s_pct']:+.2f}%"
        )
    print("=" * 102)


if __name__ == "__main__":
    raise SystemExit(main())
