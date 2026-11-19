"""对话链路 → 统一出口：把「这一次真的跑出来的产物」翻译成 result.json。

为什么不重跑（这是本模块存在的全部理由）
----------------------------------------
V1 的验收口径是「地图与指标同源」。对话跑完如果再用 ``t5.service`` 跑一遍，
磁盘上就会有两份 tripinfo：面板读新的一份、地图读旧的一份（或反过来）。
两次发车时刻由各自的随机数决定，平均速度必然差在小数点后，
验收时谁也说不清哪个数属于"刚才那句话"。

所以这里只做**翻译**，绝不启动 SUMO：

    本次运行目录的 tripinfo.xml / summary.xml / fcd.xml / cfg  →  result.json

也就是说：面板上的数、地图上的车，来自同一次仿真的同一批文件。

"有没有地图"由 cfg 决定
-----------------------
fcd.xml 与 tls_states.xml 是 cfg 里声明的输出。如果这次对话走的 cfg 没有声明，
本模块不伪造它们，而是把 ``artifacts`` 里的缺失项如实写进 result.json 的 meta，
前端据此提示"指标可用、地图不可用"，而不是拿上一轮的地图冒充。

用法
----
    from t5.unify import export

    info = export("runs/session_chat", scene_id="single_tls", vph=300, seed=42)
    print(info["result"]["metrics"]["mean_speed_ms"]["value"])
    print(info["map_ready"], info["artifacts"]["fcd"])
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any

from t5.metrics import compute_result

#: 统一出口里每个文件的角色。顺序即"前端展示优先级"。
UNIFIED_FILES: dict[str, str] = {
    "result": "result.json",
    "tripinfo": "tripinfo.xml",
    "summary": "summary.xml",
    "edgedata": "edgedata.xml",
    "fcd": "fcd.xml",
    "tls_states": "tls_states.xml",
}

#: 地图回放至少需要这两样（与 t3_replay_server 的装载条件保持一致）
MAP_REQUIRED = ("fcd",)


class UnifyError(RuntimeError):
    """这次对话没有可翻译的仿真产物（比如模型只回答、没跑车）。"""


# --------------------------------------------------------------------------
# 读 cfg
# --------------------------------------------------------------------------
def _cfg_scalar(cfg_path: Path, tag: str) -> float | None:
    """从 cfg 里取一个数字型配置（end / begin）。取不到返回 None。"""
    try:
        root = ET.parse(cfg_path).getroot()
    except (ET.ParseError, OSError):
        return None
    node = root.find(f".//{tag}")
    if node is None:
        return None
    try:
        return float((node.get("value") or "").strip())
    except ValueError:
        return None


def cfg_duration(cfg_path: str | Path) -> float | None:
    """本次仿真的结束时刻（cfg 的 ``<end>``）；读不到返回 None。

    用户说"仿真 600 秒"时，真正决定跑多久的是 cfg 里的 end，
    不是模型嘴上说的数字。这里以文件为准。
    """
    end = _cfg_scalar(Path(cfg_path), "end")
    begin = _cfg_scalar(Path(cfg_path), "begin") or 0.0
    if end is None or end <= begin:
        return None
    return end - begin


# --------------------------------------------------------------------------
# 产物盘点
# --------------------------------------------------------------------------
def artifacts_in(run_dir: str | Path) -> dict[str, bool]:
    """运行目录里现在有哪些统一出口相关文件（给前端做"能不能看地图"的判据）。"""
    base = Path(run_dir)
    return {
        key: (base / name).is_file() and (base / name).stat().st_size > 0
        for key, name in UNIFIED_FILES.items()
    }


# --------------------------------------------------------------------------
# 翻译
# --------------------------------------------------------------------------
def export(
    run_dir: str | Path,
    *,
    scene_id: str | None = None,
    scene_name: str | None = None,
    vph: float | None = None,
    seed: int | None = None,
    strategy: str | None = None,
    duration: float | None = None,
    demand_source: str | None = None,
    write: bool = True,
) -> dict[str, Any]:
    """把运行目录里本次仿真的产物翻译成 result.json。

    参数
    ----
    run_dir : 对话链路的工作目录（默认 runs/session_chat）
    vph / seed / strategy : 本次运行的实际参数，用于写进 meta 供对账；
        拿不到就传 None，不猜。
    duration : 不传则从 cfg 的 end 读；cfg 也读不到就让 metrics 从 tripinfo 推。
    demand_source : 车流是从哪来的（"用户原话" / "场景默认" / "模型参数"），
        演示时被问"这个 300 是谁定的"能直接回答。

    返回
    ----
    dict: ``{"result": <result.json 内容>, "result_path": str,
             "artifacts": {...}, "map_ready": bool, "tls_ready": bool}``
    """
    base = Path(run_dir)
    tripinfo = base / UNIFIED_FILES["tripinfo"]
    if not tripinfo.is_file() or tripinfo.stat().st_size == 0:
        raise UnifyError(
            f"{base} 里没有 tripinfo.xml —— 这次对话没有真正跑完一次仿真，"
            "无法产出统一出口。"
        )

    cfg = base / "sim.sumocfg"
    if duration is None and cfg.is_file():
        duration = cfg_duration(cfg)

    artifacts = artifacts_in(base)
    summary = base / UNIFIED_FILES["summary"]
    edgedata = base / UNIFIED_FILES["edgedata"]

    params: dict[str, Any] = {
        "vph": vph,
        "duration_s": duration,
        "seed": seed,
        "strategy": strategy,
    }
    if demand_source:
        params["demand_source"] = demand_source

    result = compute_result(
        tripinfo_path=str(tripinfo),
        summary_path=str(summary) if artifacts["summary"] else None,
        edgedata_path=str(edgedata) if artifacts["edgedata"] else None,
        duration_s=duration,
        meta={
            "generator": "t5/unify.py",
            # 前端靠这个字段区分"实时仿真"与"回放/样例"
            "source": "chat",
            "scene_id": scene_id,
            "scene_name": scene_name,
            "params": params,
            "run_dir": str(base.resolve()),
            "artifacts": artifacts,
            "finished_at": datetime.now().isoformat(timespec="seconds"),
        },
    )

    map_ready = all(artifacts[key] for key in MAP_REQUIRED)
    info = {
        "result": result,
        "result_path": str((base / UNIFIED_FILES["result"]).resolve()),
        "artifacts": artifacts,
        "map_ready": map_ready,
        # 没有信号灯的场景不导出 tls_states，这是正常情况而不是缺失
        "tls_ready": artifacts["tls_states"],
    }

    if write:
        (base / UNIFIED_FILES["result"]).write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return info


def read_result(run_dir: str | Path) -> dict[str, Any] | None:
    """读回统一出口（给页面刷新后恢复指标用）；不存在或损坏返回 None。"""
    path = Path(run_dir) / UNIFIED_FILES["result"]
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


# --------------------------------------------------------------------------
# 命令行：不打开页面也能验证"对话链路的那份产物能不能翻译"
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="把一个运行目录翻译成 result.json（不跑仿真）")
    parser.add_argument("--run-dir", default="runs/session_chat")
    parser.add_argument("--scene", default=None)
    parser.add_argument("--vph", type=float, default=None)
    parser.add_argument("--duration", type=float, default=None)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--strategy", default=None)
    parser.add_argument("--dry-run", action="store_true", help="只打印，不写 result.json")
    args = parser.parse_args(argv)

    try:
        info = export(
            args.run_dir,
            scene_id=args.scene,
            vph=args.vph,
            duration=args.duration,
            seed=args.seed,
            strategy=args.strategy,
            write=not args.dry_run,
        )
    except UnifyError as exc:
        print(f"翻译失败：{exc}", file=sys.stderr)
        return 1

    metrics = info["result"]["metrics"]
    speed = metrics["mean_speed_ms"]
    print(f"运行目录   {info['result']['meta']['run_dir']}")
    print(f"平均速度   {speed['value']:.3f} m/s  ({speed['kmh']:.2f} km/h)  口径 {speed['method']}")
    print(f"完成车辆   {metrics['vehicles_completed']} 辆   完成率 {metrics['completion_rate']:.1%}")
    print(f"产物       {', '.join(k for k, v in info['artifacts'].items() if v) or '（无）'}")
    print(f"地图可用   {'是' if info['map_ready'] else '否（本次 cfg 没导出 fcd）'}")
    if not args.dry_run:
        print(f"已写入     {info['result_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
