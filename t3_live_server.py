"""Serve live SUMO vehicle and traffic-light state for the T3 map.

Run from the project root:
    .venv\\Scripts\\python.exe t3_live_server.py

The frontend polls http://127.0.0.1:8765/api/state. The simulation is exposed
through a small standard-library HTTP server so no extra backend dependency is
needed for the first T3 deliverable.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "tools"))
from find_sumo import find_sumo_home  # noqa: E402

from t3_traci_probe import read_scene_geometry, snapshot  # noqa: E402


def _scene_bounds(scene: dict) -> dict:
    points = [
        point
        for lane in scene.get("lanes", {}).values()
        for point in lane.get("shape", [])
    ]
    if not points:
        return {"min_x": -1, "min_y": -1, "max_x": 1, "max_y": 1}
    xs = [float(point[0]) for point in points]
    ys = [float(point[1]) for point in points]
    return {
        "min_x": min(xs),
        "min_y": min(ys),
        "max_x": max(xs),
        "max_y": max(ys),
    }


class SimulationWorker:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self._lock = threading.Lock()
        self._run_gate = threading.Event()
        self._stop_requested = threading.Event()
        self._thread: threading.Thread | None = None
        self._state: dict = {
            "status": "starting",
            "time_s": 0,
            "vehicle_count": 0,
            "vehicles": [],
            "traffic_lights": [],
            "current_mean_speed_ms": 0,
            "error": None,
        }
        self._scene: dict | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="t3-sumo", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_requested.set()
        self._run_gate.set()
        if self._thread:
            self._thread.join(timeout=5)

    def control(self, action: str) -> dict:
        if action == "start":
            self._run_gate.set()
            with self._lock:
                if self._state["status"] in {"ready", "paused"}:
                    self._state["status"] = "running"
            return self.snapshot()
        if action == "pause":
            self._run_gate.clear()
            with self._lock:
                if self._state["status"] == "running":
                    self._state["status"] = "paused"
            return self.snapshot()
        if action == "resume":
            self._run_gate.set()
            with self._lock:
                if self._state["status"] == "paused":
                    self._state["status"] = "running"
            return self.snapshot()
        raise ValueError(f"Unknown control action: {action}")

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._state)

    def scene(self) -> dict:
        return dict(self._scene or {})

    def _publish(self, frame: dict, status: str) -> None:
        vehicles = frame.get("vehicles", [])
        current_mean_speed = (
            sum(float(vehicle.get("speed_ms", 0)) for vehicle in vehicles)
            / len(vehicles)
            if vehicles
            else 0
        )
        with self._lock:
            self._state = {
                **frame,
                "current_mean_speed_ms": current_mean_speed,
                "status": status,
                "error": None,
            }

    def _publish_error(self, exc: BaseException) -> None:
        with self._lock:
            self._state = {
                **self._state,
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
            }

    def _sumo_command(self) -> tuple[list[str], Path]:
        sumo_home = Path(os.environ.get("SUMO_HOME") or find_sumo_home() or "")
        if not sumo_home.is_dir():
            raise FileNotFoundError("未找到 SUMO，请设置 SUMO_HOME")
        os.environ["SUMO_HOME"] = str(sumo_home)
        os.environ["PATH"] = str(sumo_home / "bin") + os.pathsep + os.environ.get("PATH", "")

        binary = "sumo-gui.exe" if self.args.gui and os.name == "nt" else "sumo.exe" if os.name == "nt" else "sumo"
        output_dir = ROOT / "runs" / "t3_live"
        output_dir.mkdir(parents=True, exist_ok=True)
        cfg = Path(self.args.cfg).resolve()
        command = [
            str(sumo_home / "bin" / binary),
            "-c",
            str(cfg),
            "--no-step-log",
            "true",
            "--end",
            str(self.args.steps),
            "--summary-output",
            str(output_dir / "summary.xml"),
            "--tripinfo-output",
            str(output_dir / "tripinfo.xml"),
        ]
        return command, output_dir

    def _run(self) -> None:
        import traci

        try:
            command, _ = self._sumo_command()
            label = "t3_live"
            traci.start(command, label=label)
            scene = read_scene_geometry(traci)
            scene["bounds"] = _scene_bounds(scene)
            scene["source"] = "live"
            self._scene = scene
            self._publish(snapshot(traci, traci.simulation.getTime()), "ready")

            while not self._stop_requested.is_set():
                if not self._run_gate.wait(timeout=0.2):
                    with self._lock:
                        if self._state["status"] == "running":
                            self._state["status"] = "paused"
                    continue

                if traci.simulation.getTime() >= self.args.steps - 1:
                    if not self.args.loop:
                        self._publish(snapshot(traci, traci.simulation.getTime()), "finished")
                        break
                    traci.close()
                    traci.start(command, label=label)
                    scene = read_scene_geometry(traci)
                    scene["bounds"] = _scene_bounds(scene)
                    scene["source"] = "live"
                    self._scene = scene
                    self._publish(snapshot(traci, 0), "running")
                    continue

                traci.simulationStep()
                self._publish(
                    snapshot(traci, traci.simulation.getTime()),
                    "running" if self._run_gate.is_set() else "paused",
                )
                time.sleep(self.args.frame_interval)
        except BaseException as exc:
            traceback.print_exc()
            self._publish_error(exc)
        finally:
            try:
                traci.close()
            except Exception:
                pass

    def wait_until_ready(self, timeout_s: float = 15.0) -> bool:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            state = self.snapshot()
            if state["status"] in {"ready", "running", "paused", "error"}:
                return state["status"] != "error"
            time.sleep(0.1)
        return False


def build_handler(worker: SimulationWorker):
    class Handler(BaseHTTPRequestHandler):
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

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/api/health":
                self._json({"ok": True, "state": worker.snapshot()})
                return
            if parsed.path == "/api/scene":
                self._json({"ok": True, "scene": worker.scene()})
                return
            if parsed.path == "/api/state":
                self._json({"ok": True, "state": worker.snapshot()})
                return
            if parsed.path == "/api/control":
                action = parse_qs(parsed.query).get("action", [""])[0]
                try:
                    self._json({"ok": True, "state": worker.control(action)})
                except ValueError as exc:
                    self._json({"ok": False, "error": str(exc)}, status=400)
                return
            self._json({"ok": False, "error": "Not found"}, status=404)

        def log_message(self, fmt: str, *args) -> None:
            print(f"[t3-live] {fmt % args}")

    return Handler


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cfg",
        default=str(ROOT / "scenes" / "single_tls" / "sim.sumocfg"),
        help="SUMO configuration file",
    )
    parser.add_argument("--steps", type=int, default=600, help="simulation end time")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--frame-interval", type=float, default=0.08)
    parser.add_argument("--loop", action="store_true", help="restart simulation after the end")
    parser.add_argument("--gui", action="store_true", help="open SUMO-GUI")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    worker = SimulationWorker(args)
    worker.start()
    if not worker.wait_until_ready():
        print("T3 simulation failed to start:", worker.snapshot(), file=sys.stderr)
        worker.stop()
        return 2

    server = ThreadingHTTPServer((args.host, args.port), build_handler(worker))
    print(f"T3 live API: http://{args.host}:{args.port}", flush=True)
    print("Endpoints: /api/health, /api/scene, /api/state, /api/control?action=start|pause|resume", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        worker.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
