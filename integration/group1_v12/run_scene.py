#!/usr/bin/env python3
"""SkyBound 共用运行入口 V1.2

一条命令完成：校验场景 -> 启动 SUMO -> 生成 tripinfo/summary/log -> 输出指标 JSON。

用法:
    python run_scene.py cross.sumocfg
    python run_scene.py cross.sumocfg --end 300 --seed 42
    python run_scene.py single.sumocfg --gui
    python run_scene.py cross.sumocfg --out results/cross_test

作为函数调用（供二组后台接入）:
    from run_scene import run_scene
    result = run_scene("cross.sumocfg", end=600, seed=42)
    result["metrics"]["mean_speed_m_s"]

指标口径:
    mean_speed_m_s = Σ routeLength / Σ duration   （tripinfo，完成行程）
    total_co2_kg   = Σ CO2_abs / 1e6               （SUMO 原始单位 mg）
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


HERE = Path(__file__).resolve().parent
CHECK_SCRIPT = HERE / "check_scene.py"


def _utf8_stdout() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _cfg_end(cfg: Path) -> float | None:
    try:
        root = ET.parse(cfg).getroot()
        element = root.find(".//time/end")
        if element is not None and element.get("value"):
            return float(element.get("value"))
    except Exception:
        pass
    return None


def _last_summary_time(summary: Path) -> float | None:
    if not summary.is_file():
        return None
    last: float | None = None
    try:
        for _event, element in ET.iterparse(summary, events=("end",)):
            if element.tag == "step" and element.get("time"):
                last = float(element.get("time"))
            element.clear()
    except Exception:
        return last
    return last


def _validate(cfg: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, str(CHECK_SCRIPT), str(cfg)],
        cwd=str(cfg.parent),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    output = (proc.stdout or "").strip()
    result: dict[str, Any] | None = None
    for line in reversed(output.splitlines()):
        text = line.strip()
        if text.startswith("{") and text.endswith("}"):
            try:
                result = json.loads(text)
                break
            except json.JSONDecodeError:
                continue
    if result is None:
        raise RuntimeError(f"校验脚本未返回 JSON（退出码 {proc.returncode}）:\n{output[-800:]}")
    result["returncode"] = proc.returncode
    return result


def _summarize_tripinfo(tripinfo: Path) -> dict[str, Any]:
    count = 0
    route_length_sum = 0.0
    duration_sum = 0.0
    time_loss_sum = 0.0
    waiting_sum = 0.0
    co2_mg_sum = 0.0

    if tripinfo.is_file():
        for _event, element in ET.iterparse(tripinfo, events=("end",)):
            if element.tag != "tripinfo":
                continue
            count += 1
            route_length_sum += float(element.get("routeLength") or 0.0)
            duration_sum += float(element.get("duration") or 0.0)
            time_loss_sum += float(element.get("timeLoss") or 0.0)
            waiting_sum += float(element.get("waitingTime") or 0.0)
            # SUMO 1.28 writes emissions as a child element; older versions
            # may put the same attributes directly on <tripinfo>.
            emissions = element.find("emissions")
            co2_source = emissions if emissions is not None else element
            co2_mg_sum += float(co2_source.get("CO2_abs") or 0.0)
            element.clear()

    mean_speed = route_length_sum / duration_sum if duration_sum > 0 else None
    return {
        "completed_trips": count,
        "route_length_sum_m": round(route_length_sum, 3),
        "duration_sum_s": round(duration_sum, 3),
        "mean_speed_m_s": round(mean_speed, 3) if mean_speed is not None else None,
        "mean_speed_km_h": round(mean_speed * 3.6, 3) if mean_speed is not None else None,
        "avg_travel_time_s": round(duration_sum / count, 3) if count else None,
        "avg_time_loss_s": round(time_loss_sum / count, 3) if count else None,
        "avg_waiting_time_s": round(waiting_sum / count, 3) if count else None,
        "total_co2_kg": round(co2_mg_sum / 1_000_000.0, 6),
    }


def _new_output_dir(cfg: Path, out_dir: str | None) -> Path:
    if out_dir:
        target = Path(out_dir).expanduser().resolve()
    else:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        target = cfg.parent / "runs" / f"{cfg.stem}_{stamp}"
    target.mkdir(parents=True, exist_ok=True)
    return target


def run_scene(
    cfg_path: str,
    *,
    gui: bool = False,
    end: float | None = None,
    out_dir: str | None = None,
    seed: int = 42,
    validate: bool = True,
) -> dict[str, Any]:
    """Validate and run one .sumocfg, then return metrics with units in field names."""
    cfg = Path(cfg_path).expanduser().resolve()
    if not cfg.is_file():
        raise FileNotFoundError(f"找不到场景配置: {cfg}")

    validation = _validate(cfg) if validate else {"status": "skipped", "errors": 0, "items": []}
    if validate and validation.get("status") != "success":
        raise ValueError(f"场景校验未通过，已阻止运行: {validation.get('errors')} 个错误")

    binary = "sumo-gui" if gui else "sumo"
    if shutil.which(binary) is None:
        raise RuntimeError(f"未找到 {binary}，请确认 SUMO 已安装并加入 PATH")

    output_dir = _new_output_dir(cfg, out_dir)
    tripinfo = output_dir / "tripinfo.xml"
    summary = output_dir / "summary.xml"
    log = output_dir / "sumo.log"
    metrics_file = output_dir / "metrics.json"

    sim_end = end if end is not None else _cfg_end(cfg)
    cmd = [
        binary,
        "-c",
        str(cfg),
        "--quit-on-end",
        "--tripinfo-output",
        str(tripinfo),
        "--summary-output",
        str(summary),
        "--device.emissions.probability",
        "1.0",
        "--seed",
        str(seed),
        "--no-step-log",
    ]
    if end is not None:
        cmd += ["--end", str(end)]

    started = time.time()
    with log.open("w", encoding="utf-8") as handle:
        handle.write(" ".join(cmd) + "\n")
        handle.flush()
        proc = subprocess.run(
            cmd,
            cwd=str(cfg.parent),
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            text=True,
        )
    elapsed = time.time() - started

    if proc.returncode != 0:
        tail = "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-12:])
        raise RuntimeError(f"SUMO 运行失败（退出码 {proc.returncode}）:\n{tail}")

    if sim_end is None:
        sim_end = _last_summary_time(summary)

    metrics = _summarize_tripinfo(tripinfo)
    hours = (sim_end / 3600.0) if sim_end and sim_end > 0 else None
    metrics["throughput_veh_h"] = round(metrics["completed_trips"] / hours, 3) if hours else None

    result = {
        "status": "success",
        "run_id": output_dir.name,
        "scene": cfg.stem,
        "cfg": str(cfg),
        "output_dir": str(output_dir),
        "tripinfo": str(tripinfo),
        "summary": str(summary),
        "log": str(log),
        "seed": seed,
        "sim_end_s": sim_end,
        "wall_time_s": round(elapsed, 3),
        "used_gui": bool(gui),
        "validation": validation,
        "metrics": metrics,
    }
    metrics_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    result["metrics_file"] = str(metrics_file)
    return result


def _print_summary(result: dict[str, Any]) -> None:
    m = result["metrics"]
    print("\n" + "=" * 56)
    print(f"场景      : {result['scene']}")
    print(f"run_id    : {result['run_id']}")
    print(f"仿真结束  : {result['sim_end_s']} s    实际耗时: {result['wall_time_s']} s")
    print(f"完成行程  : {m['completed_trips']}")
    print(f"平均速度  : {m['mean_speed_m_s']} m/s ({m['mean_speed_km_h']} km/h)")
    print(f"平均行程  : {m['avg_travel_time_s']} s")
    print(f"CO2 总排放: {m['total_co2_kg']} kg")
    print(f"输出目录  : {result['output_dir']}")
    print("=" * 56)


def main() -> int:
    _utf8_stdout()
    parser = argparse.ArgumentParser(description="校验并运行一个 SUMO 场景，输出指标 JSON")
    parser.add_argument("cfg", help=".sumocfg 路径")
    parser.add_argument("--gui", action="store_true", help="使用 sumo-gui（默认 sumo）")
    parser.add_argument("--end", type=float, default=None, help="覆盖仿真结束时间（秒）")
    parser.add_argument("--seed", type=int, default=42, help="随机种子，默认 42")
    parser.add_argument("--out", default=None, help="输出目录，默认 runs/<场景名>_<时间戳>")
    parser.add_argument("--no-validate", action="store_true", help="跳过运行前校验")
    args = parser.parse_args()

    try:
        result = run_scene(
            args.cfg,
            gui=args.gui,
            end=args.end,
            out_dir=args.out,
            seed=args.seed,
            validate=not args.no_validate,
        )
    except Exception as exc:
        error = {"status": "error", "scene": Path(args.cfg).stem, "message": str(exc)}
        print(f"❌ {exc}")
        print(json.dumps(error, ensure_ascii=False))
        return 1

    _print_summary(result)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
