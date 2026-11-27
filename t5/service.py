"""T5 执行层：工作台 / 命令行 / 测试共用的**唯一**运行入口。

为什么要有这一层
----------------
V1 的验收要求是「三种输入 → 同一套仿真与展示流程 → 一个数」。
如果工作台自己拼一套参数、对话链路再拼一套，就会出现
"同一个场景、同一组参数、两个平均速度"的经典事故——
谁也说不清哪个数才是验收数。

这一层只做三件事：

1. 把 (场景 id, 流量, 时长, 种子, 策略) 翻译成 ``t5.run_case.run_one`` 的调用；
2. 把产物落到固定目录：
   - 单次运行 → ``runs/session_chat``（与对话链路同目录，地图/主面板读这里）
   - 双策略对比 → ``runs/compare``（**独立目录**，不被单次运行清掉，
     两次运行的结果与回放要同时留着才能做对比）
3. 单次运行前清掉上一次的产物，避免前端展示"新旧混合"的数。

不做的事：不启动 LLM、不走 MCP、不计算指标（指标在 ``t5/metrics.py``）。

用法
----
    from t5 import service

    result = service.run_once("single_tls", vph=600, duration=600)
    print(result["metrics"]["mean_speed_ms"]["value"])

    comparison = service.run_compare("single_tls", vph=600)
    for row in comparison["rows"]:
        print(row["strategy"], row["mean_speed_ms"])
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from t5.run_case import build_comparison, load_scene, run_one  # noqa: E402

#: 与对话链路共用的"本次运行"目录。改这里等于改前端的默认读图位置。
DEFAULT_OUT_DIR = ROOT / "runs" / "session_chat"

#: 双策略对比的独立目录。**故意不放在 session_chat 下**：那里每次单跑都会清空，
#: 一清两次运行的产物就没了，回放也断。对比目录里每个策略一个子目录，
#: 全部产物（result/fcd/tls_states/tripinfo/summary/edgedata/sim.sumocfg）都留着。
DEFAULT_COMPARE_DIR = ROOT / "runs" / "compare"

#: 重跑前会被清掉的产物类型（都是本模块自己写出来的文件）
_CLEAN_PATTERNS = ("*.xml", "*.sumocfg", "*.log", "*.json")
_PROTECTED = {"index.json"}


class T5Error(RuntimeError):
    """运行层可预期的失败（场景不存在、SUMO 没装、入口边对不上……）。"""


# --------------------------------------------------------------------------
# 场景信息（给工作台做下拉框与参数校验用，不触发仿真）
# --------------------------------------------------------------------------
def available_strategies(scene_id: str) -> list[str]:
    """场景声明的信号策略 id；无信号场景返回空列表。"""
    scene = load_scene(scene_id)
    return [s.get("id") for s in (scene.get("tls") or {}).get("strategies") or [] if s.get("id")]


def scene_summary(scene_id: str) -> dict[str, Any]:
    """工作台要展示的场景元数据（进出口数量、默认参数、是否支持 T5 运行）。"""
    scene = load_scene(scene_id)
    entry = scene.get("_index_entry", {}) or {}
    defaults = scene.get("default_params", {}) or {}
    return {
        "id": scene_id,
        "name": scene.get("name") or entry.get("name"),
        "entry_edges": len(scene.get("entry_edges") or []),
        "exit_edges": len(scene.get("exit_edges") or []),
        "strategies": available_strategies(scene_id),
        "has_tls": bool((scene.get("tls") or {}).get("has_tls")),
        "default_vph": (defaults.get("routes") or {}).get("vph"),
        "default_duration_s": (defaults.get("run") or {}).get("duration_s"),
        "default_seed": (defaults.get("routes") or {}).get("seed"),
        # T5 靠场景包里的进出口边自己生成需求，缺了就跑不了
        "runnable": bool(scene.get("entry_edges") and scene.get("exit_edges")),
    }


def check_runnable(scene_id: str) -> tuple[bool, str]:
    """T5 能不能跑这个场景；返回 (可运行, 原因)。"""
    try:
        info = scene_summary(scene_id)
    except (RuntimeError, FileNotFoundError, json.JSONDecodeError) as exc:
        return False, str(exc)
    if not info["runnable"]:
        return False, (
            "该场景的 scene.json 没有 entry_edges / exit_edges，"
            "T5 无法自动生成需求。请补齐进出口边声明，或改用对话链路。"
        )
    if info["entry_edges"] != info["exit_edges"]:
        # 不阻断，但要让使用者知道配对是"一对一"的
        return True, (
            f"进口 {info['entry_edges']} 个 / 出口 {info['exit_edges']} 个，"
            "按对向直行配对，多余的进出口不参与需求。"
        )
    return True, ""


# --------------------------------------------------------------------------
# 产物目录
# --------------------------------------------------------------------------
def reset_outputs(out_dir: Path | None = None) -> list[str]:
    """清掉上一次运行的产物（只删本模块写出的那几类文件）。"""
    target = Path(out_dir or DEFAULT_OUT_DIR)
    if not target.is_dir():
        return []
    removed: list[str] = []
    for pattern in _CLEAN_PATTERNS:
        for path in sorted(target.glob(pattern)):
            if path.name.lower() in _PROTECTED or not path.is_file():
                continue
            try:
                path.unlink()
                removed.append(path.name)
            except OSError:
                continue
    compare_dir = target / "compare"
    if compare_dir.is_dir():
        shutil.rmtree(compare_dir)
        removed.append("compare/")
    return removed


def list_outputs(out_dir: Path | None = None) -> dict[str, Path]:
    """本次运行产出了哪些文件（键是给人看的名字）。"""
    target = Path(out_dir or DEFAULT_OUT_DIR)
    wanted = {
        "指标 result.json": "result.json",
        "对比表 compare.json": "compare.json",
        "逐车 tripinfo.xml": "tripinfo.xml",
        "逐秒 summary.xml": "summary.xml",
        "逐边 edgedata.xml": "edgedata.xml",
        "排队 queue.xml": "queue.xml",
        "运行配置 sim.sumocfg": "sim.sumocfg",
        "路径 routes.rou.xml": "routes.rou.xml",
        "仿真日志 sumo.log": "sumo.log",
    }
    found: dict[str, Path] = {}
    for label, name in wanted.items():
        path = target / name
        if path.is_file():
            found[label] = path
    for net in sorted(target.glob("*.net.xml")):
        found[f"路网 {net.name}"] = net
    return found


# --------------------------------------------------------------------------
# 运行
# --------------------------------------------------------------------------
def run_once(
    scene_id: str,
    vph: float | None = None,
    duration: float | None = None,
    seed: int | None = None,
    strategy: str | None = None,
    out_dir: Path | None = None,
    clean: bool = True,
) -> dict[str, Any]:
    """跑一次，返回 result.json 的内容（同目录已落盘一份）。"""
    target = Path(out_dir or DEFAULT_OUT_DIR)
    target.mkdir(parents=True, exist_ok=True)
    if clean:
        reset_outputs(target)
    try:
        result = run_one(
            scene_id=scene_id,
            vph=vph,
            duration=duration,
            seed=seed,
            strategy=strategy,
            out_dir=target,
        )
    except (RuntimeError, FileNotFoundError) as exc:
        raise T5Error(str(exc)) from exc
    return result


def run_compare(
    scene_id: str,
    vph: float | None = None,
    duration: float | None = None,
    seed: int | None = None,
    out_dir: Path | None = None,
    mirror_to: Path | None = None,
) -> dict[str, Any]:
    """把场景声明的全部策略各跑一次并对比（V1「两种规则策略对比」验收项）。

    产物布局（对宋的页面是**契约**，只增不改）::

        runs/compare/compare.json          ← 对比表，页面只读这一个
        runs/compare/<strategy>/           ← 每个策略一整套产物
            result.json fcd.xml tls_states.xml tripinfo.xml
            summary.xml edgedata.xml queue.xml sim.sumocfg

    为什么不放在 ``runs/session_chat``（以前就是这样，是个坑）：
    单次运行会清空那个目录，一清两次运行的产物就没了，回放断、对比表指空。

    ``mirror_to``：把基准策略那一套复制到"直播目录"（工作台传
    ``runs/session_chat``），地图回放与主面板仍然读得到东西。
    对比产物本体仍在 ``runs/compare``，单次运行清不到它。
    """
    strategies = available_strategies(scene_id)
    if len(strategies) < 2:
        raise T5Error(
            f"场景 {scene_id} 只声明了 {len(strategies)} 个策略，无法对比。"
            "需要 scene.json 的 tls.strategies 至少两个。"
        )

    base = Path(out_dir or DEFAULT_COMPARE_DIR).resolve()
    base.mkdir(parents=True, exist_ok=True)
    _reset_compare_dir(base, strategies)

    runs: list[dict[str, Any]] = []
    for name in strategies:
        runs.append(
            run_once(
                scene_id,
                vph=vph,
                duration=duration,
                seed=seed,
                strategy=name,
                out_dir=base / name,
                clean=True,
            )
        )

    comparison = build_comparison(runs)
    (base / "compare.json").write_text(
        json.dumps(comparison, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    baseline = runs[0]
    if mirror_to is not None:
        comparison["_mirrored_to"] = str(_mirror_baseline(baseline, Path(mirror_to)))

    comparison["_baseline_result"] = baseline
    comparison["_strategies"] = strategies
    comparison["_compare_dir"] = str(base)
    return comparison


def _reset_compare_dir(base: Path, strategies: list[str]) -> list[str]:
    """只删自己写出来的东西：上一份 compare.json 和各策略子目录。

    故意不做 ``rmtree(base)``：对比目录里可能还有别人放的东西（比如导出的
    zip、图片），整体删风险太大，收益却只是"目录更干净"。
    """
    removed: list[str] = []
    manifest = base / "compare.json"
    if manifest.is_file():
        try:
            manifest.unlink()
            removed.append("compare.json")
        except OSError:
            pass
    for name in strategies:
        sub = base / name
        if sub.is_dir():
            shutil.rmtree(sub, ignore_errors=True)
            removed.append(f"{name}/")
    return removed


def _mirror_baseline(run: dict[str, Any], target: Path) -> Path:
    """把基准策略的全套产物复制到直播目录，保证地图/主面板/导出区不掉线。"""
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    reset_outputs(target)
    source = Path(run["_out_dir"])
    for item in sorted(source.iterdir()):
        if item.is_file():
            try:
                shutil.copy2(item, target / item.name)
            except OSError:
                continue
    return target


# --------------------------------------------------------------------------
# 结果 → 前端指标卡
# --------------------------------------------------------------------------
def dashboard_patch(result: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """把 result.json 映射成 app_chat 顶部四张卡的格式。

    只更新有数据的卡片；CO2 不在 T5 的口径范围内，保持原值不动
    （避免出现"T5 跑完 CO2 归零"这种假象）。
    """
    metrics = result.get("metrics") or {}
    speed = (metrics.get("mean_speed_ms") or {}).get("value")
    travel = metrics.get("avg_travel_time_s")
    completed = metrics.get("vehicles_completed")

    previous = previous or {}
    patch = {
        "mean_speed": {
            "value": f"{float(speed):.3f} m/s" if speed is not None else "N/A",
            "delta": _delta(speed, (previous.get("mean_speed") or {}).get("raw"), "m/s", 3),
            "raw": float(speed) if speed is not None else None,
        },
        "travel_time": {
            "value": f"{float(travel):.1f} s" if travel is not None else "N/A",
            "delta": _delta(travel, (previous.get("travel_time") or {}).get("raw"), "s", 1),
            "raw": float(travel) if travel is not None else None,
        },
        "completed_trips": {
            "value": f"{int(completed)}" if completed is not None else "N/A",
            "delta": _delta(completed, (previous.get("completed_trips") or {}).get("raw"), "", 0),
            "raw": float(completed) if completed is not None else None,
        },
    }
    return patch


def _delta(value: Any, previous: Any, unit: str, digits: int) -> str | None:
    if value is None or previous is None:
        return None
    try:
        change = float(value) - float(previous)
    except (TypeError, ValueError):
        return None
    suffix = f" {unit}" if unit else ""
    return f"{change:+.{digits}f}{suffix} vs last run"


# --------------------------------------------------------------------------
# 命令行：不打开 Streamlit 也能验证"工作台那条路"是通的
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    import argparse

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="以工作台的方式跑 T5（单跑落 runs/session_chat，对比落 runs/compare）"
    )
    parser.add_argument("--scene", default="single_tls")
    parser.add_argument("--vph", type=float, default=None)
    parser.add_argument("--duration", type=float, default=None)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--strategy", default=None)
    parser.add_argument("--compare", action="store_true", help="跑全部策略并对比")
    parser.add_argument("--out", default=None)
    parser.add_argument(
        "--mirror",
        action="store_true",
        help="对比跑完后把基准策略复制到 runs/session_chat（给地图/主面板看）",
    )
    args = parser.parse_args(argv)

    try:
        if args.compare:
            mirror = DEFAULT_OUT_DIR if args.mirror else None
            data = run_compare(args.scene, args.vph, args.duration, args.seed, args.out, mirror)
            print(json.dumps({k: v for k, v in data.items() if not k.startswith("_")},
                             ensure_ascii=False, indent=2))
        else:
            data = run_once(
                args.scene, args.vph, args.duration, args.seed, args.strategy, args.out
            )
            print(json.dumps(data["metrics"], ensure_ascii=False, indent=2))
    except T5Error as exc:
        print(f"运行失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
