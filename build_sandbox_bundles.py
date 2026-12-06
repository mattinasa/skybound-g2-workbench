"""把张耘瑄交付的 preset 场景跑成可秒开的回放包（供事件与政策沙盘库使用）。

四个沙盘卡片 -> 回放包映射：
  morning_peak  : peak_bus      actuated / static 双策略（1200 vph + 3 条公交线）
  workzone      : construction  actuated / static 双策略（北进口占道施工）
  policy_split  : policy_before / policy_after 各一路（2x2 新开支路前后对比）
  uav_patrol    : construction  复用施工场景（前端点击时自动打开 UAV 视野）

产物放 demo/sandbox/<card>/<side>.json.gz，结构就是 t3_replay_server 的 bundle。
用法：python build_sandbox_bundles.py
"""

from __future__ import annotations

import gzip
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import t3_replay_server as rp  # noqa: E402

SUMO_BIN = Path(r"C:/Program Files (x86)/SUMO/bin/sumo.exe")
SCENES = ROOT / "scenes"
OUT = ROOT / "demo" / "sandbox"
SEED = 42
DURATION = 600

#: (卡片id, 场景目录, [(侧别, 策略附加文件), ...])
JOBS = [
    ("morning_peak", "peak_bus",
     [("actuated", "tls_actuated.add.xml"), ("static", "tls_static.add.xml")]),
    ("workzone", "construction",
     [("actuated", "tls_actuated.add.xml"), ("static", "tls_static.add.xml")]),
    ("policy_split", "policy_before", [("before", None)]),
    ("policy_split", "policy_after", [("after", None)]),
]


def write_cfg(work: Path, net: str, rou: str, add: str | None) -> None:
    additional = (f'\n        <additional-files value="{add}"/>' if add else "")
    tls_out = ('\n        <timedEvent type="SaveTLSStates" source="A0" dest="tls_states.xml"/>'
               if add else "")
    cfg = f"""<?xml version="1.0" encoding="UTF-8"?>
<configuration>
    <input>
        <net-file value="{net}"/>
        <route-files value="{rou}"/>{additional}
    </input>
    <time><begin value="0"/><end value="{DURATION}"/></time>
    <output>
        <fcd-output value="fcd.xml"/>
        <tripinfo-output value="tripinfo.xml"/>
        <summary-output value="summary.xml"/>
    </output>
    <processing><time-to-teleport value="300"/><seed value="{SEED}"/></processing>
    <report><no-step-log value="true"/><no-warnings value="true"/></report>
</configuration>
"""
    (work / "sim.sumocfg").write_text(cfg, encoding="utf-8")
    if tls_out:
        # SaveTLSStates 必须放进 additional 文件，不能写在 main cfg 的 output 里
        (work / "tls_dump.add.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n<additional>' + tls_out +
            '\n</additional>\n', encoding="utf-8")
        s = (work / "sim.sumocfg").read_text(encoding="utf-8")
        s = s.replace('value="' + add + '"',
                      'value="' + add + ',tls_dump.add.xml"')
        (work / "sim.sumocfg").write_text(s, encoding="utf-8")


def run_one(card: str, scene: str, side: str, add: str | None) -> dict:
    src = SCENES / scene
    work = ROOT / "_sandbox_work" / card / side
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)

    for name in src.iterdir():
        if name.is_file() and name.suffix in (".xml", ".net.xml", ".rou.xml"):
            shutil.copy2(name, work / name.name)

    net = "net.net.xml" if (work / "net.net.xml").exists() else "single.net.xml"
    rou = "routes.rou.xml" if (work / "routes.rou.xml").exists() else "single.rou.xml"
    write_cfg(work, net, rou, add)

    cmd = [str(SUMO_BIN), "-c", "sim.sumocfg", "--seed", str(SEED),
           "--end", str(DURATION), "--no-step-log", "true", "--no-warnings"]
    proc = subprocess.run(cmd, cwd=str(work), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(f"sumo({scene}/{side}) rc={proc.returncode}: "
                           + ((proc.stdout or "") + (proc.stderr or ""))[-1200:])
    if not (work / "fcd.xml").is_file():
        raise RuntimeError(f"sumo({scene}/{side}) 未产出 fcd.xml")

    bundle = rp.build_replay_bundle_from_dir(work, case_id=f"{card}_{side}")
    meta = json.loads((src / "scene.json").read_text(encoding="utf-8"))
    bundle["sandbox"] = {
        "card": card, "side": side, "scene": scene,
        "title": meta.get("name"), "description": meta.get("description"),
    }
    if card == "workzone":
        # 施工时间窗：让 🚧 标记在回放中按时段高亮
        cz = meta.get("construction") or {}
        bundle["workzone"] = {
            "edge_id": cz.get("edge_id", "top0A0"),
            "lane_id": cz.get("closed_lane_id", "top0A0_0"),
            "side": "北进口", "start_s": 100, "end_s": 400,
            "x": 195.2, "y": 300.0,
            "label": "🚧 北进口占道施工",
        }
    if card == "uav_patrol":
        bundle["workzone"] = {
            "edge_id": "top0A0", "lane_id": "top0A0_0", "side": "北进口",
            "start_s": 100, "end_s": 400, "x": 195.2, "y": 300.0,
            "label": "🚧 北进口占道施工",
        }

    dest_dir = OUT / card
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{side}.json.gz"
    payload = json.dumps(bundle, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    dest.write_bytes(gzip.compress(payload, compresslevel=6))

    frames = bundle.get("frame_count", len(bundle.get("frames", [])))
    return {"card": card, "side": side, "scene": scene,
            "frames": frames, "raw_kb": round(len(payload) / 1024, 1),
            "gz_kb": round(dest.stat().st_size / 1024, 1)}


def main() -> None:
    if not SUMO_BIN.is_file():
        raise SystemExit(f"找不到 SUMO: {SUMO_BIN}")
    results = []
    for card, scene, sides in JOBS:
        for side, add in sides:
            print(f"[sandbox] 跑 {card}/{side} <- {scene} ...", flush=True)
            results.append(run_one(card, scene, side, add))
    shutil.rmtree(ROOT / "_sandbox_work", ignore_errors=True)
    manifest = {"schema_version": 1, "generated_by": "build_sandbox_bundles.py",
                "jobs": results}
    (OUT / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
