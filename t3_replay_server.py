"""同源回放服务：把 T5 那次仿真的轨迹按秒回放给 T3 地图。

为什么需要它
------------
原来的 t3_live_server.py 自己起一个 SUMO 跑场景自带的 routes.rou.xml（固定 400 辆），
而指标来自 t5/service.py 另一次运行（按 vph 生成需求，600 veh/h 只有 100 辆）。
于是同一块屏幕上，地图跑的是 A 份需求，指标报的是 B 份需求——两次仿真两个数。

这个服务不开 SUMO，只读 T5 那次运行留在同一目录的文件：
    fcd.xml          每步每辆车的 x / y / angle / speed
    tls_states.xml   每步每个信号灯的 state
    net.net.xml      车道几何
指标来自同目录的 result.json。画面和数字因此必然出自同一次仿真。

HTTP 契约与 t3_live_server.py 完全一致（/api/health、/api/scene、
/api/state、/api/control），所以前端和工作台一行都不用改：
停掉 t3_live_server，起这个，然后刷新页面即可。

用法
----
    # 1) 先让 T5 跑一次（会自动产出 fcd.xml / tls_states.xml）
    python -m t5.service --scene single_tls --vph 600 --duration 600

    # 2) 起回放服务（默认读 runs/session_chat）
    python t3_replay_server.py

    # 3) 双击 start_t3_map.bat 打开地图

同端口多数据源（云端部署用，本地并排对比也可以省掉 8766）
    python t3_replay_server.py --port 8765 \
        --mount /left=runs/compare/actuated --mount /right=runs/compare/static

之后前端把 `?api=` 指到 `http://host:8765/left`、`http://host:8765/right`，
两个地图实例共用一个端口。挂载点的数据源是锁定的：/api/replay 不允许换目录，
保证演示页左侧永远是 actuated、右侧永远是 static。

前端轮询的是 /api/state，进度由本服务的时间轴推进，与真实仿真耗时无关。
"""

from __future__ import annotations

import argparse
import bisect
import json
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent
DEFAULT_RUN_DIR = ROOT / "runs" / "session_chat"


def safe_run_dir(text: str | Path) -> Path:
    """把请求里的 run_dir 收成绝对路径，并限制在本仓库内。

    切场景要按路径读文件，不校验路径就等于给局域网开了任意文件读取。
    """
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    path = path.resolve()
    if path != ROOT and ROOT not in path.parents:
        raise ValueError(f"run_dir 必须在本仓库内：{path}")
    return path

#: 单帧最多回传多少辆车（与 t3_traci_probe.snapshot 保持一致）
MAX_VEHICLES = 200


# --------------------------------------------------------------------------
# 读文件
# --------------------------------------------------------------------------
def _parse_shape(text: str | None) -> list[list[float]]:
    """net.xml 的 shape="x,y x,y" -> [[x, y], ...]"""
    if not text:
        return []
    points: list[list[float]] = []
    for chunk in text.split():
        if "," not in chunk:
            continue
        xs, ys = chunk.split(",", 1)
        try:
            points.append([round(float(xs), 3), round(float(ys), 3)])
        except ValueError:
            continue
    return points


def load_scene_geometry(net_file: Path) -> dict:
    """直接从路网文件读车道几何，不依赖 TraCI。"""
    root = ET.parse(net_file).getroot()
    lanes: dict[str, dict] = {}
    for lane in root.iter("lane"):
        lane_id = lane.get("id")
        if not lane_id:
            continue
        shape = _parse_shape(lane.get("shape"))
        if not shape:
            continue
        try:
            length = round(float(lane.get("length", 0.0)), 3)
        except ValueError:
            length = 0.0
        lanes[lane_id] = {"shape": shape, "length_m": length}

    xs = [p[0] for lane in lanes.values() for p in lane["shape"]]
    ys = [p[1] for lane in lanes.values() for p in lane["shape"]]
    bounds = {
        "min_x": min(xs) if xs else 0.0,
        "min_y": min(ys) if ys else 0.0,
        "max_x": max(xs) if xs else 0.0,
        "max_y": max(ys) if ys else 0.0,
    }
    tls_ids = [tl.get("id") for tl in root.findall("tlLogic") if tl.get("id")]
    # 路口中心给地图前端画斑马线 / 停止线 / 信号灯用；internal junction 以 ":" 开头，跳过。
    junctions: list[dict] = []
    for jn in root.iter("junction"):
        jid = jn.get("id") or ""
        if jid.startswith(":"):
            continue
        try:
            jx, jy = float(jn.get("x", 0)), float(jn.get("y", 0))
        except (TypeError, ValueError):
            continue
        junctions.append({"id": jid, "x": jx, "y": jy})
    return {
        # 只统计外部车道；":" 开头的是路口内部连接段，不计入实际车道数
        "lane_count": sum(1 for lid in lanes if not lid.startswith(":")),
        "lanes": lanes,
        "traffic_light_ids": tls_ids,
        "junctions": junctions,
        "bounds": bounds,
        "source": "replay:fcd",
    }


def load_fcd(fcd_file: Path) -> tuple[list[float], dict[float, list[dict]]]:
    """返回 (排序后的时间轴, {time: [vehicle]})。"""
    root = ET.parse(fcd_file).getroot()
    by_time: dict[float, list[dict]] = {}
    for step in root.iter("timestep"):
        try:
            t = round(float(step.get("time", 0.0)), 3)
        except ValueError:
            continue
        vehicles = []
        for veh in step.findall("vehicle"):
            try:
                vehicles.append(
                    {
                        "id": veh.get("id"),
                        "x": round(float(veh.get("x", 0.0)), 3),
                        "y": round(float(veh.get("y", 0.0)), 3),
                        "speed_ms": round(float(veh.get("speed", 0.0)), 3),
                        "angle_deg": round(float(veh.get("angle", 0.0)), 2),
                    }
                )
            except (TypeError, ValueError):
                continue
        by_time[t] = vehicles
    return sorted(by_time), by_time


def load_tls(tls_file: Path) -> dict[float, list[dict]]:
    """返回 {time: [{id, phase, state}]}；文件不存在时返回空（无信号场景）。"""
    if not tls_file.is_file():
        return {}
    root = ET.parse(tls_file).getroot()
    by_time: dict[float, list[dict]] = {}
    for row in root.iter("tlsState"):
        try:
            t = round(float(row.get("time", 0.0)), 3)
        except ValueError:
            continue
        try:
            phase = int(row.get("phase", 0))
        except ValueError:
            phase = 0
        by_time.setdefault(t, []).append(
            {
                "id": row.get("id"),
                "phase": phase,
                "state": row.get("state") or "",
            }
        )
    return by_time


# --------------------------------------------------------------------------
# 一次性回放包（前端零轮询）
# --------------------------------------------------------------------------
def build_replay_bundle(worker: "ReplayWorker", case_id: str = "") -> dict:
    """把整场回放导出成一份 JSON：场景几何 + 每帧车辆/信号灯。

    前端加载一次就放到内存，之后本地 rAF 插值播放，不再每秒请求 /api/state。
    数据结构刻意与现有 /api/state 的 SimulationState 对齐，前端切换来源时
    不需要两套渲染代码。
    """
    with worker._lock:
        times = list(worker._times)
        fcd = {t: [dict(v) for v in vs] for t, vs in worker._fcd.items()}
        tls = {t: [dict(x) for x in xs] for t, xs in worker._tls.items()}
        scene = dict(worker._scene)
        scene_id = worker._scene_id
    last_tls = max(tls) if tls else None
    frames: list[dict] = []
    for t in times:
        vehicles = fcd.get(t, [])
        lights = tls.get(t) or (tls.get(last_tls) if last_tls is not None else None) or []
        speeds = [v.get("speed_ms", 0.0) for v in vehicles]
        frames.append(
            {
                "time_s": t,
                "vehicles": vehicles,
                "vehicle_count": len(vehicles),
                "traffic_lights": lights,
                "current_mean_speed_ms": (
                    round(sum(speeds) / len(speeds), 3) if speeds else 0.0
                ),
            }
        )
    return {
        "ok": True,
        "case_id": case_id or worker.current_scene_id(),
        "scene_id": scene_id,
        "scene": scene,
        "duration_s": times[-1] if times else 0.0,
        "frame_count": len(frames),
        "source": "replay",
        "frames": frames,
    }


def build_replay_bundle_from_dir(run_dir: Path, case_id: str = "") -> dict:
    """从运行目录直接导出回放包（给预设 JSON 生成脚本复用）。"""
    fcd_file = Path(run_dir) / "fcd.xml"
    tls_file = Path(run_dir) / "tls_states.xml"
    net_file = None
    preferred = Path(run_dir) / "net.net.xml"
    if preferred.is_file():
        net_file = preferred
    else:
        candidates = sorted(Path(run_dir).glob("*.net.xml"))
        net_file = candidates[0] if candidates else None
    if net_file is None:
        raise FileNotFoundError(f"{run_dir} 里没有 *.net.xml")
    times, fcd = load_fcd(fcd_file)
    tls = load_tls(tls_file)
    scene = load_scene_geometry(net_file)

    class _StandIn:
        pass

    stub = _StandIn()
    stub._lock = threading.Lock()
    stub._times = times
    stub._fcd = fcd
    stub._tls = tls
    stub._scene = scene
    stub._scene_id = Path(run_dir).name
    return build_replay_bundle(stub, case_id or Path(run_dir).name)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# 回放
# --------------------------------------------------------------------------
class ReplayWorker:
    def __init__(self, args: argparse.Namespace, locked: bool = False) -> None:
        self.args = args
        # 挂载模式下数据源锁定：/api/replay 不能再换目录（演示页左右两路必须各归各的策略）
        self.locked = locked
        self.run_dir = Path(args.run_dir).resolve()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_requested = threading.Event()
        self._index = 0
        self._status = "starting"
        self._error: str | None = None
        self._times: list[float] = []
        self._fcd: dict[float, list[dict]] = {}
        self._tls: dict[float, list[dict]] = {}
        self._scene: dict = {}
        self._scene_id = ""
        self._metrics: dict = {}

    # ---- 装载 ----
    @staticmethod
    def _find_net(run_dir: Path) -> Path | None:
        """路网文件名随场景而定（net.net.xml / single.net.xml / ...），不能写死。"""
        preferred = run_dir / "net.net.xml"
        if preferred.is_file():
            return preferred
        candidates = sorted(run_dir.glob("*.net.xml"))
        return candidates[0] if candidates else None

    def load(self, run_dir: str | Path | None = None) -> None:
        """（重新）装载一个运行目录。

        支持在服务运行中换目录：先在局部变量里把文件全部读通，
        最后持锁一次性替换——否则回放线程会看到"帧数已换、索引还是旧的"。
        """
        target = Path(run_dir).resolve() if run_dir else self.run_dir
        net_file = self._find_net(target)
        fcd_file = target / "fcd.xml"
        tls_file = target / "tls_states.xml"
        result_file = target / "result.json"

        missing = [
            name
            for name, path in (("*.net.xml", net_file), ("fcd.xml", fcd_file))
            if path is None or not Path(path).is_file()
        ]
        if missing:
            raise FileNotFoundError(
                f"{target} 里缺少 {', '.join(missing)}。\n"
                "轨线要由同一次仿真运行产出，请先跑一次：\n"
                f"    .venv\\Scripts\\python.exe -m t5.service "
                f"--scene single_tls --vph 600 --duration 600 --out \"{target}\""
            )

        times, fcd = load_fcd(fcd_file)
        if not times:
            raise ValueError(f"{fcd_file} 里没有 timestep，文件可能是空的")
        tls = load_tls(tls_file)
        scene = load_scene_geometry(net_file)

        scene_id = ""
        metrics: dict = {}
        if result_file.is_file():
            try:
                data = json.loads(result_file.read_text(encoding="utf-8"))
                scene_id = str(data.get("meta", {}).get("scene_id") or "")
                metrics = data.get("metrics") or {}
            except (json.JSONDecodeError, OSError):
                pass
        scene_id = scene_id or target.name

        with self._lock:
            self.run_dir = target
            self._times = times
            self._fcd = fcd
            self._tls = tls
            self._scene = scene
            self._scene_id = scene_id
            self._metrics = metrics
            self._index = 0
            self._error = None
            self._status = "ready"

    def reload(self, run_dir: str | Path) -> dict:
        """换数据源：读通新目录后重置到 ready，由调用方再点「从头播」。"""
        with self._lock:
            self._status = "switching"
        try:
            self.load(run_dir)
        except Exception as exc:
            with self._lock:
                self._status = "error"
                self._error = f"{type(exc).__name__}: {exc}"
            raise
        return self.summary()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="t3-replay", daemon=True)
        self._thread.start()

    # ---- 状态 ----
    def _frame_at(self, index: int) -> dict:
        t = self._times[index]
        vehicles = self._fcd.get(t, [])
        lights: list[dict] = []
        if self._tls:
            lights = self._tls.get(t) or self._tls.get(max(self._tls))
            if lights is None:
                lights = []
        speeds = [v["speed_ms"] for v in vehicles]
        return {
            "status": self._status,
            "scene_id": self._scene_id,
            "time_s": t,
            "vehicle_count": len(vehicles),
            "vehicles": vehicles[:MAX_VEHICLES],
            "traffic_lights": lights,
            "current_mean_speed_ms": round(sum(speeds) / len(speeds), 3) if speeds else 0.0,
            "error": self._error,
        }

    def snapshot(self) -> dict:
        with self._lock:
            index = min(self._index, len(self._times) - 1)
        return self._frame_at(index)

    def scene(self) -> dict:
        return dict(self._scene)

    def current_scene_id(self) -> str:
        return self._scene_id

    def summary(self) -> dict:
        """给 /api/health 用：证明画面与指标出自同一次运行。"""
        with self._lock:
            run_dir, scene_id = str(self.run_dir), self._scene_id
            frames = len(self._times)
            duration = self._times[-1] if self._times else 0
            has_tls = bool(self._tls)
            metrics = self._metrics
        speed = metrics.get("mean_speed_ms") or {}
        interval = float(getattr(self.args, "frame_interval", 0.5) or 0.5)
        return {
            "source": "replay",
            "run_dir": run_dir,
            "scene_id": scene_id,
            "frames": frames,
            "duration_s": duration,
            "has_traffic_lights": has_tls,
            "metrics_mean_speed_ms": speed.get("value") if isinstance(speed, dict) else speed,
            "metrics_vehicles_inserted": metrics.get("vehicles_inserted"),
            "playback_speed": round(1.0 / interval, 3),
        }

    # ---- 控制 ----
    def control(self, action: str) -> dict:
        with self._lock:
            if action == "start":
                if self._status in {"finished", "stopped"}:
                    self._index = 0
                self._status = "running"
            elif action == "pause":
                if self._status == "running":
                    self._status = "paused"
            elif action == "resume":
                if self._status == "paused":
                    self._status = "running"
            elif action == "stop":
                self._status = "stopped"
            else:
                raise ValueError(f"Unknown control action: {action}")
        if action == "start" and self._thread is None:
            self.start()
        return self.snapshot()

    def seek(self, seconds: float) -> dict:
        with self._lock:
            idx = bisect.bisect_right(self._times, seconds) - 1
            self._index = max(0, min(idx, len(self._times) - 1))
        return self.snapshot()

    def stop(self) -> dict:
        self._stop_requested.set()
        with self._lock:
            self._status = "stopped"
        if self._thread:
            self._thread.join(timeout=3)
        return self.snapshot()

    # ---- 主循环 ----
    def _run(self) -> None:
        try:
            while not self._stop_requested.is_set():
                time.sleep(self.args.frame_interval)
                with self._lock:
                    if self._status != "running":
                        continue
                    # 每轮重算末帧：reload 换过数据源后帧数会变，不能缓存
                    last = len(self._times) - 1
                    if self._index >= last:
                        if self.args.loop:
                            self._index = 0
                            continue
                        self._status = "finished"
                        continue
                    self._index += 1
        except BaseException as exc:  # pragma: no cover - 只用于兜底
            traceback.print_exc()
            with self._lock:
                self._status = "error"
                self._error = f"{type(exc).__name__}: {exc}"


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def match_mount(
    routes: dict[str, ReplayWorker], path: str
) -> tuple[str, ReplayWorker, str]:
    """按最长前缀选挂载点，返回 (前缀, worker, 去掉前缀后的子路径)。

    ``routes`` 的键是路径前缀（如 "/left"），空字符串表示默认数据源（单源模式）。
    """
    best = ""
    for prefix in routes:
        if not prefix:
            continue
        if (path == prefix or path.startswith(prefix + "/")) and len(prefix) > len(best):
            best = prefix
    if best in routes:
        worker = routes[best]
    else:
        # 未命中任何挂载前缀：优先落到默认数据源，挂载模式下落到第一个挂载点
        best = ""
        worker = routes.get("") or next(iter(routes.values()))
    sub = path[len(best):] or "/"
    return best, worker, sub


def dispatch_api(
    handler, worker: ReplayWorker, sub: str, query: dict, routes: dict[str, ReplayWorker] | None = None
) -> None:
    """处理 ``/api/*`` 的 JSON 路由（sub 已去掉挂载前缀）。

    抽成模块级函数是为了复用：serve_demo.py 的 handler 也调它，
    避免复制第二份 API 契约。handler 只需提供 ``_json`` 方法。
    """
    if sub == "/api/health":
        if handler.mount_prefix:
            handler._json(
                {"ok": True, "state": worker.snapshot(), "replay": worker.summary()}
            )
        else:
            # 单源模式保持原契约；多挂载模式下裸 /api/health 汇总各路状态
            mounts = {p: w.summary() for p, w in (routes or {}).items() if p}
            payload = {"ok": True, "state": worker.snapshot(), "replay": worker.summary()}
            if mounts:
                payload["mounts"] = mounts
            handler._json(payload)
        return
    if sub == "/api/scene":
        # 回放模式下场景由 run-dir 决定，忽略 ?scene= 切换请求
        handler._json(
            {
                "ok": True,
                "scene_id": worker.current_scene_id(),
                "scene": worker.scene(),
            }
        )
        return
    if sub == "/api/replay":
        # 工作台「切场景」用：把回放切到另一个运行目录，无需重启进程
        requested = query.get("run_dir", [""])[0].strip()
        if not requested:
            handler._json({"ok": True, "replay": worker.summary()})
            return
        if worker.locked:
            handler._json(
                {"ok": False,
                 "error": "该挂载点的数据源已锁定（演示页左右两路各归各的策略）"},
                status=403,
            )
            return
        try:
            target = safe_run_dir(requested)
            info = worker.reload(target)
        except (ValueError, FileNotFoundError, ET.ParseError) as exc:
            handler._json({"ok": False, "error": str(exc)}, status=400)
            return
        except OSError as exc:
            handler._json({"ok": False, "error": f"读文件失败：{exc}"}, status=500)
            return
        handler._json({"ok": True, "replay": info, "state": worker.snapshot()})
        return
    if sub == "/api/state":
        handler._json({"ok": True, "state": worker.snapshot()})
        return
    if sub == "/api/control":
        action = query.get("action", [""])[0]
        if action == "seek":
            try:
                seconds = float(query.get("t", ["0"])[0])
            except ValueError:
                handler._json({"ok": False, "error": "t 必须是数字"}, status=400)
                return
            handler._json({"ok": True, "state": worker.seek(seconds)})
            return
        if action == "speed":
            # 倍速：1 = 实时，2 = 两秒仿真压成一秒。多挂载模式下所有 worker
            # 共享同一个 args Namespace，改一处左右两路会一起变速，保持并排同步。
            raw = query.get("value", [""])[0]
            try:
                value = float(raw)
            except ValueError:
                handler._json({"ok": False, "error": "value 必须是数字"}, status=400)
                return
            if not 0.25 <= value <= 20:
                handler._json({"ok": False, "error": "倍速需在 0.25 ~ 20 之间"}, status=400)
                return
            worker.args.frame_interval = 1.0 / value
            # 不返回 snapshot：服务刚启动、还没 load 数据源时调速也应当成功
            handler._json(
                {
                    "ok": True,
                    "speed": value,
                    "frame_interval": worker.args.frame_interval,
                }
            )
            return
        try:
            handler._json({"ok": True, "state": worker.control(action)})
        except ValueError as exc:
            handler._json({"ok": False, "error": str(exc)}, status=400)
        return
    handler._json({"ok": False, "error": "Not found"}, status=404)


def build_handler(routes: dict[str, ReplayWorker]):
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
            query = parse_qs(parsed.query)
            prefix, worker, sub = match_mount(routes, parsed.path)
            self.mount_prefix = prefix
            dispatch_api(self, worker, sub, query, routes)

        def log_message(self, fmt: str, *args) -> None:
            print(f"[t3-replay] {fmt % args}")

    return Handler


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="把 T5 那次仿真的轨迹回放给 T3 地图（同源，不开 SUMO）"
    )
    parser.add_argument(
        "--run-dir",
        default=str(DEFAULT_RUN_DIR),
        help="T5 的运行产物目录（需含 fcd.xml / net.net.xml，默认 runs/session_chat）",
    )
    parser.add_argument(
        "--mount",
        action="append",
        default=[],
        metavar="PREFIX=RUN_DIR",
        help=(
            "同端口挂载多个数据源，如 --mount /left=runs/compare/actuated（可重复）。"
            "挂载后各前缀下的 API 各自独立，数据源锁定不可切换"
        ),
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--frame-interval",
        type=float,
        default=0.5,
        help="每个仿真秒的墙钟耗时，0.5 = 2 倍速（默认，车流看得清）",
    )
    parser.add_argument(
        "--speed",
        type=float,
        default=None,
        help="回放倍速：1 = 实时，2 = 2 倍速；给此值会覆盖 --frame-interval",
    )
    parser.add_argument("--loop", action="store_true", default=True, help="播完从头循环（默认开）")
    parser.add_argument("--no-loop", dest="loop", action="store_false")
    args = parser.parse_args()
    if args.speed is not None:
        if not 0.25 <= args.speed <= 20:
            parser.error("--speed 需在 0.25 ~ 20 之间")
        args.frame_interval = 1.0 / args.speed
    if args.frame_interval <= 0:
        parser.error("--frame-interval 必须大于 0")
    return args


def _normalize_prefix(text: str) -> str:
    """把用户写的 mount 前缀规范成 "/xxx" 形式。"""
    text = text.strip()
    if not text.startswith("/"):
        text = "/" + text
    return text.rstrip("/") or "/"


def main() -> int:
    args = parse_args()
    routes: dict[str, ReplayWorker] = {}

    for spec in args.mount:
        prefix_text, _, run_dir_text = spec.partition("=")
        prefix = _normalize_prefix(prefix_text)
        if not run_dir_text.strip():
            print(f"ERROR: --mount 需要 PREFIX=RUN_DIR 形式，收到 {spec!r}")
            return 2
        if prefix in routes:
            print(f"ERROR: 挂载前缀重复：{prefix}")
            return 2
        worker = ReplayWorker(args, locked=True)
        try:
            worker.load(run_dir_text.strip())
        except (FileNotFoundError, ValueError, ET.ParseError) as exc:
            print(f"ERROR: 挂载 {prefix} <- {run_dir_text}: {exc}")
            return 2
        routes[prefix] = worker

    single_worker: ReplayWorker | None = None
    if not routes:
        single_worker = ReplayWorker(args)
        try:
            single_worker.load()
        except (FileNotFoundError, ValueError, ET.ParseError) as exc:
            print(f"ERROR: {exc}")
            return 2
        routes[""] = single_worker
        info = single_worker.summary()
        print(f"[t3-replay] 数据源 {info['run_dir']}")
        print(
            f"[t3-replay] 场景 {info['scene_id']} · {info['frames']} 帧 · "
            f"{info['duration_s']:.0f} s · 信号灯 {'有' if info['has_traffic_lights'] else '无'}"
        )
        print(f"[t3-replay] 同源指标 平均速度 {info['metrics_mean_speed_ms']} m/s")
    else:
        for prefix, worker in routes.items():
            info = worker.summary()
            print(
                f"[t3-replay] 挂载 {prefix} <- {info['run_dir']}"
                f" · {info['scene_id']} · {info['frames']} 帧"
                f" · 平均速度 {info['metrics_mean_speed_ms']} m/s"
            )
    print(f"[t3-replay] 回放倍速 {1.0 / args.frame_interval:.2f}x（每仿真秒 {args.frame_interval:g} s）")
    print(f"[t3-replay] 监听 http://{args.host}:{args.port}  （Ctrl+C 退出）")

    for worker in routes.values():
        worker.start()
        worker.control("start")

    server = ThreadingHTTPServer((args.host, args.port), build_handler(routes))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[t3-replay] 收到中断，正在退出")
    finally:
        for worker in routes.values():
            worker.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
