import { useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import TrafficCanvas from "./TrafficCanvas";
import type { SimulationState, Vehicle, WorkzoneMarker } from "./types";
import {
  caseFromApi,
  createController,
  formatClock,
  normalizeBundle,
  sampleBundle,
  type ReplayBundle,
} from "./playback";

// 双地图并排：URL 可带 ?api= 覆盖后端端口、?case= 指定回放案例。
// 发布沙箱对 iframe 内的子请求只认 sharecode；从自身 URL 读出后拼到每个
// 请求上，不依赖浏览器 cookie，避免"实时服务未连接"黑屏。
const urlParams = new URLSearchParams(window.location.search);
const API_BASE =
  urlParams.get("api") ?? import.meta.env.VITE_T3_API ?? "http://127.0.0.1:8765";
const SHARECODE = urlParams.get("sharecode") ?? "";
function apiUrl(path: string): string {
  if (!SHARECODE) return path;
  return `${path}${path.includes("?") ? "&" : "?"}sharecode=${encodeURIComponent(SHARECODE)}`;
}
const INITIAL_CASE = urlParams.get("case") ?? caseFromApi(API_BASE);
// 演示页 iframe 用 ?view=map：只留大地图，隐去侧栏与指标行，小尺寸下也看得清
const DEMO_MODE = urlParams.get("view") === "map";
// 首页总控需要知道是哪一路被单独调整，用于如实更新"两路是否同步"提示。
const MAP_SIDE = API_BASE.includes("right")
  ? "右路"
  : API_BASE.includes("left")
    ? "左路"
    : "地图";

const EMPTY_STATE: SimulationState = {
  status: "starting",
  scene_id: INITIAL_CASE,
  time_s: 0,
  vehicle_count: 0,
  vehicles: [],
  traffic_lights: [],
  current_mean_speed_ms: 0,
  error: null,
};

const SPEEDS = [0.5, 1, 2, 4] as const;

function statusLabel(status: SimulationState["status"]): string {
  const labels: Record<SimulationState["status"], string> = {
    starting: "正在加载回放",
    switching: "正在切换案例",
    ready: "等待开始",
    running: "回放中",
    paused: "已暂停",
    stopping: "正在停止",
    stopped: "回放已停止",
    finished: "本轮已结束",
    error: "加载失败",
  };
  return labels[status];
}

function signalColor(value: string): string {
  if (value === "G") return "#40e884";
  if (value === "g") return "#26a965";
  if (value === "Y" || value === "y") return "#f5c84b";
  return "#ff5f6d";
}

function signalGroups(state: string): Array<{ value: string; count: number }> {
  const groups: Array<{ value: string; count: number }> = [];
  for (const value of state) {
    const previous = groups.at(-1);
    if (previous?.value === value) previous.count += 1;
    else groups.push({ value, count: 1 });
  }
  return groups;
}

function closestSceneCenter(scene: ReplayBundle["scene"]): string {
  const centerX = (scene.bounds.min_x + scene.bounds.max_x) / 2;
  const centerY = (scene.bounds.min_y + scene.bounds.max_y) / 2;
  return `中心坐标 ${centerX.toFixed(0)}, ${centerY.toFixed(0)} m`;
}

export default function App() {
  const [scene, setScene] = useState<ReplayBundle["scene"] | null>(null);
  const [caseId, setCaseId] = useState(INITIAL_CASE);
  const [online, setOnline] = useState(false);
  const [ready, setReady] = useState(false);
  const [message, setMessage] = useState("正在加载回放数据…");
  const [selectedVehicleId, setSelectedVehicleId] = useState<string | null>(null);
  // 占道施工标注：由父页面在下达新仿真时一并注入，随播放时间显隐。
  const [workzone, setWorkzone] = useState<WorkzoneMarker | null>(null);
  // 无人机巡检示意开关：纯前端视觉标注，不接真实设备。
  const [droneOn, setDroneOn] = useState(false);
  // 播放器只有一个实例，全部高频状态在 ref 里；UI 用 10Hz 的 tick 同步显示。
  const controllerRef = useRef(createController());
  const [uiTick, setUiTick] = useState(0);
  const bump = () => setUiTick((n) => n + 1);

  const applyBundle = (raw: unknown, source: "live" | "preset") => {
    const bundle = normalizeBundle(raw, caseId, source);
    if (!bundle) throw new Error("回放数据为空或格式不正确");
    const ctrl = controllerRef.current;
    ctrl.data = bundle;
    ctrl.time = 0;
    ctrl.speed = 1;
    ctrl.playing = true;
    ctrl.lastRealAt = performance.now();
    setScene(bundle.scene);
    setReady(true);
    setSelectedVehicleId(null);
    setMessage("");
    bump();
  };

  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;

    async function healthCheck(): Promise<boolean> {
      try {
        const controller = new AbortController();
        const timeout = window.setTimeout(() => controller.abort(), 3000);
        try {
          const response = await fetch(apiUrl(`${API_BASE}/api/health`), {
            cache: "no-store",
            signal: controller.signal,
          });
          if (!response.ok) return false;
          const payload = (await response.json()) as { ok?: boolean };
          return payload.ok !== false;
        } finally {
          window.clearTimeout(timeout);
        }
      } catch {
        return false;
      }
    }

    async function loadData(isOnline: boolean): Promise<boolean> {
      const liveUrl = apiUrl(`${API_BASE}/api/replay/${encodeURIComponent(caseId)}`);
      const presetUrl = apiUrl(`/presets/${encodeURIComponent(caseId)}.json`);
      const urls = isOnline ? [liveUrl, presetUrl] : [presetUrl];
      let lastError: unknown = null;
      for (const url of urls) {
        try {
          const response = await fetch(url, { cache: "no-store" });
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          const raw = await response.json();
          if (cancelled) return false;
          applyBundle(raw, url === liveUrl ? "live" : "preset");
          return true;
        } catch (error) {
          lastError = error;
        }
      }
      if (cancelled) return false;
      setReady(false);
      setMessage(
        lastError instanceof Error ? lastError.message : "回放数据加载失败",
      );
      return false;
    }

    let lastOnline: boolean | null = null;
    async function refresh(force = false) {
      const ok = await healthCheck();
      if (cancelled) return;
      if (ok !== lastOnline || force) {
        lastOnline = ok;
        setOnline(ok);
        await loadData(ok);
      }
    }

    void refresh(true);
    // 只探测轻量 /api/health；回放数据一次加载完，不再逐秒拉 /api/state。
    timer = window.setInterval(() => void refresh(), 10000);
    return () => {
      cancelled = true;
      if (timer) window.clearInterval(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [caseId]);

  useEffect(() => {
    const timer = window.setInterval(bump, 100);
    return () => window.clearInterval(timer);
  }, []);

  // 首页总控：接收父页面广播的指令，两路地图各自同步执行。
  // 直接操作 controllerRef（稳定引用），不复用会随渲染重建的普通函数，避免闭包旧值。
  useEffect(() => {
    function onMessage(event: MessageEvent) {
      const data = event.data as
        | {
            source?: string;
            action?: string;
            value?: number;
            t?: number;
            bundle?: unknown;
            workzone?: WorkzoneMarker | null;
          }
        | null;
      if (!data || data.source !== "skybound-host") return;
      const controller = controllerRef.current;

      // 父页面下达一次新仿真：把整场轨迹一次性注入内存，立即从头 60FPS 播放。
      // 走与初始加载相同的 normalizeBundle，复用宋的零轮询 rAF 插值链路。
      if (data.action === "loadBundle") {
        try {
          const bundle = normalizeBundle(data.bundle, caseId, "live");
          if (!bundle) throw new Error("轨迹数据为空或格式不正确");
          controller.data = bundle;
          controller.time = 0;
          controller.speed = 1;
          controller.playing = true;
          controller.lastRealAt = performance.now();
          setScene(bundle.scene);
          setWorkzone(data.workzone ?? null);
          setReady(true);
          setSelectedVehicleId(null);
          setMessage("");
          setOnline(true);
          bump();
        } catch (error) {
          setMessage(error instanceof Error ? error.message : "轨迹注入失败");
        }
        return;
      }

      // UAV 巡检联动：允许宿主页面直接开关俯视感知框（沙盘库 UAV 卡用）
      if (data.action === "drone") {
        setDroneOn(Boolean(data.value));
        return;
      }
      if (!controller.data) return;
      switch (data.action) {
        case "pause":
          controller.playing = false;
          break;
        case "resume":
          if (controller.time >= controller.data.duration_s) controller.time = 0;
          controller.playing = true;
          break;
        case "seek":
          controller.time = Math.max(
            0,
            Math.min(Number(data.t) || 0, controller.data.duration_s),
          );
          controller.playing = true;
          break;
        case "speed":
          controller.speed = Number(data.value) || 1;
          break;
        default:
          return;
      }
      controller.lastRealAt = performance.now();
      bump();
    }
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const ctrl = controllerRef.current;
  const bundle = ctrl.data;
  const display = useMemo(
    () => (bundle ? sampleBundle(bundle, ctrl.time) : EMPTY_STATE),
    // 播放头存在 ref 里，靠 uiTick 让 UI 每 100ms 重新采样一次
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [bundle, ready, uiTick],
  );
  const selectedVehicle: Vehicle | null = useMemo(
    () => display.vehicles.find((vehicle) => vehicle.id === selectedVehicleId) ?? null,
    [display.vehicles, selectedVehicleId],
  );
  const signal = display.traffic_lights[0];
  const duration = bundle?.duration_s ?? 0;
  const sceneTitle =
    bundle?.scene_id === "single_tls"
      ? "单路口信号场景"
      : bundle?.scene_id === "single_test"
        ? "2×2 网格测试场景"
        : caseId;

  // 嵌在首页里单独操作时，回告父页面以便状态文字如实提示"两路可能不同步"。
  // 顶层独立打开（window.parent === window）时不发，避免无意义消息。
  function notifyLocal() {
    if (window.parent === window) return;
    try {
      window.parent.postMessage({ source: "skybound-map", side: MAP_SIDE }, "*");
    } catch {
      // 跨域场景忽略，不影响本地播放
    }
  }

  function togglePlay() {
    const controller = controllerRef.current;
    if (!controller.data) return;
    if (!controller.playing && controller.time >= controller.data.duration_s) {
      controller.time = 0;
    }
    controller.playing = !controller.playing;
    controller.lastRealAt = performance.now();
    bump();
    notifyLocal();
  }

  function chooseSpeed(value: number) {
    controllerRef.current.speed = value;
    controllerRef.current.lastRealAt = performance.now();
    bump();
    notifyLocal();
  }

  function seek(seconds: number) {
    const controller = controllerRef.current;
    if (!controller.data) return;
    controller.time = Math.max(0, Math.min(seconds, controller.data.duration_s));
    controller.lastRealAt = performance.now();
    bump();
    notifyLocal();
  }

  // 顶部双状态指示灯：后台连接 + 回放数据，各自独立亮灯。
  // 断网/断后台时第一盏自动转黄并降级到预设 Demo，与验收口径一致。
  return (
    <main className={`app-shell${DEMO_MODE ? " demo-mode" : ""}`}>
      <div className="status-lamps" role="status" aria-label="运行状态指示">
        <div className={`lamp ${online ? "online" : "offline"}`}>
          <i />
          <span>后台服务</span>
          <b>{online ? "已连接" : "未连接"}</b>
        </div>
        <div className={`lamp ${ready ? "online" : "offline"}`}>
          <i />
          <span>回放数据</span>
          <b>{ready ? "就绪" : "加载中"}</b>
        </div>
        <span className="lamp-hint">
          {online ? "可实际实时测试" : "断网时自动切换预设 Demo"}
        </span>
      </div>

      {!DEMO_MODE && (
        <>
          <header className="topbar">
            <div>
              <p className="eyebrow">TEAM SKYBOUND · 交通仿真实验室</p>
              <h1>路口车流回放</h1>
            </div>
          </header>

          <section className="metric-row">
            <article>
              <span>仿真时间</span>
              <strong>{display.time_s.toFixed(0)}<small> s</small></strong>
            </article>
            <article>
              <span>在途车辆</span>
              <strong>{display.vehicle_count}<small> 辆</small></strong>
            </article>
            <article>
              <span>瞬时均速</span>
              <strong>
                {(display.current_mean_speed_ms * 3.6).toFixed(1)}
                <small> km/h</small>
              </strong>
            </article>
            <article>
              <span>信号相位</span>
              <strong>{signal ? `#${signal.phase}` : "—"}</strong>
            </article>
          </section>
        </>
      )}

      <section className="workspace">
        <div className="map-card">
          <div className="map-header">
            <div>
              <p className="section-label">路网回放</p>
              <h2>{sceneTitle}</h2>
            </div>
            <div className="map-meta">
              <span className={`status-pill ${ready ? (ctrl.playing ? "running" : "paused") : "error"}`}>
                {ready ? statusLabel(display.status) : "加载中"}
              </span>
              <span>{scene ? `${scene.lane_count} 条车道` : "等待场景"}</span>
            </div>
          </div>
          <div className="canvas-wrap">
            <TrafficCanvas
              scene={scene}
              state={display}
              selectedVehicleId={selectedVehicleId}
              onSelectVehicle={setSelectedVehicleId}
              focusRadius={DEMO_MODE ? 60 : undefined}
              playbackRef={controllerRef}
              workzone={workzone}
              droneOn={droneOn}
            />
            {!ready && (
              <div className="offline-overlay">
                <strong>回放数据加载中</strong>
                <p>{message}</p>
                <p>已自动尝试预设演示案例</p>
              </div>
            )}
          </div>
          <div className="playback-bar">
            <div className="playback-controls">
              <button
                className="play-toggle"
                onClick={togglePlay}
                disabled={!ready}
                aria-label={ctrl.playing ? "暂停回放" : "播放回放"}
              >
                {ctrl.playing ? "Ⅱ" : "▶"}
              </button>
              <div className="speed-group" role="group" aria-label="播放倍速">
                {SPEEDS.map((value) => (
                  <button
                    key={value}
                    className={ctrl.speed === value ? "active" : ""}
                    onClick={() => chooseSpeed(value)}
                    disabled={!ready}
                  >
                    {value}x
                  </button>
                ))}
              </div>
              <label
                className={`drone-toggle ${droneOn ? "on" : ""}`}
                title="在地图上叠加 UAV 俯视感知框（示意）"
              >
                <input
                  type="checkbox"
                  checked={droneOn}
                  onChange={(event) => setDroneOn(event.target.checked)}
                />
                🚁 开启 UAV 无人机巡检视野
              </label>
            </div>
            <div className="playback-track">
              <input
                className="playback-range"
                type="range"
                min={0}
                max={duration || 1}
                step={0.5}
                value={Math.min(ctrl.time, duration || 1)}
                onChange={(event) => seek(Number(event.target.value))}
                disabled={!ready}
                style={
                  {
                    "--progress": `${duration ? (ctrl.time / duration) * 100 : 0}%`,
                  } as CSSProperties
                }
                aria-label="回放进度"
              />
              <span className="playback-clock">
                {formatClock(ctrl.time)} / {formatClock(duration)}
              </span>
            </div>
          </div>
        </div>

        {!DEMO_MODE && (
        <aside className="side-panel">
          <section className="control-card">
            <p className="section-label">运行控制</p>
            <div className="button-row">
              <select
                value={caseId}
                onChange={(event) => setCaseId(event.target.value)}
                aria-label="选择回放案例"
              >
                <option value="actuated">感应控制</option>
                <option value="static">固定配时</option>
                <option value="session">单次运行</option>
              </select>
              <button className="secondary" onClick={togglePlay} disabled={!ready}>
                {ctrl.playing ? "暂停" : "继续"}
              </button>
              <button className="danger" onClick={() => seek(0)} disabled={!ready}>
                回到起点
              </button>
            </div>
            <p className="hint">
              {scene ? closestSceneCenter(scene) : "等待回放场景数据"}
            </p>
          </section>

          <section className="signal-card">
            <p className="section-label">信号状态</p>
            <div className="signal-title">
              <strong>{signal?.id ?? "—"}</strong>
              <span>{signal ? `相位 ${signal.phase}` : "等待信号"}</span>
            </div>
            <div className="signal-groups">
              {signal
                ? signalGroups(signal.state).map((group, index) => (
                    <div className="signal-group" key={`${group.value}-${index}`}>
                      <i style={{ background: signalColor(group.value) }} />
                      <span>组 {index + 1}</span>
                      <code>{group.value.repeat(Math.min(group.count, 5))}</code>
                    </div>
                  ))
                : null}
            </div>
          </section>

          <section className="vehicle-card">
            <p className="section-label">车辆详情</p>
            {selectedVehicle ? (
              <>
                <h3>{selectedVehicle.id}</h3>
                <dl>
                  <div>
                    <dt>速度</dt>
                    <dd>{(selectedVehicle.speed_ms * 3.6).toFixed(1)} km/h</dd>
                  </div>
                  <div>
                    <dt>坐标</dt>
                    <dd>
                      {selectedVehicle.x.toFixed(1)},{" "}
                      {selectedVehicle.y.toFixed(1)}
                    </dd>
                  </div>
                  <div>
                    <dt>朝向</dt>
                    <dd>{selectedVehicle.angle_deg.toFixed(0)}°</dd>
                  </div>
                </dl>
              </>
            ) : (
              <p className="empty-selection">点击地图中的车辆查看回放状态</p>
            )}
          </section>
        </aside>
        )}
      </section>
    </main>
  );
}
