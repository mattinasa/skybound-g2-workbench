import { useEffect, useMemo, useRef, useState } from "react";
import TrafficCanvas from "./TrafficCanvas";
import type { FrameBuffer, SceneGeometry, SimulationState, Vehicle } from "./types";

// 双地图并排：URL 可带 ?api= 覆盖后端端口、?run= 指定初始回放目录，
// 都不带时行为与原来完全一致（连默认 8765，播服务当前的数据源）。
const urlParams = new URLSearchParams(window.location.search);
const API_BASE =
  urlParams.get("api") ?? import.meta.env.VITE_T3_API ?? "http://127.0.0.1:8765";
// 发布沙箱对 iframe 内的子请求只认 sharecode；从自身 URL 读出后拼到每个
// API 请求上，不依赖浏览器 cookie，避免"实时服务未连接"黑屏。
const SHARECODE = urlParams.get("sharecode") ?? "";
function apiUrl(path: string): string {
  if (!SHARECODE) return path;
  return `${path}${path.includes("?") ? "&" : "?"}sharecode=${encodeURIComponent(SHARECODE)}`;
}
const INITIAL_RUN_DIR = urlParams.get("run") ?? "";
// 演示页 iframe 用 ?view=map：只留大地图，隐去侧栏与指标行，小尺寸下也看得清
const DEMO_MODE = urlParams.get("view") === "map";

const EMPTY_STATE: SimulationState = {
  status: "starting",
  scene_id: "single_tls",
  time_s: 0,
  vehicle_count: 0,
  vehicles: [],
  traffic_lights: [],
  current_mean_speed_ms: 0,
  error: null,
};

function statusLabel(status: SimulationState["status"]): string {
  const labels: Record<SimulationState["status"], string> = {
    starting: "正在连接 SUMO",
    switching: "正在切换场景",
    ready: "等待开始",
    running: "仿真运行中",
    paused: "已暂停",
    stopping: "正在停止",
    stopped: "仿真已停止",
    finished: "本轮已结束",
    error: "连接失败",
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

function closestSceneCenter(scene: SceneGeometry): string {
  const centerX = (scene.bounds.min_x + scene.bounds.max_x) / 2;
  const centerY = (scene.bounds.min_y + scene.bounds.max_y) / 2;
  return `中心坐标 ${centerX.toFixed(0)}, ${centerY.toFixed(0)} m`;
}

export default function App() {
  const [scene, setScene] = useState<SceneGeometry | null>(null);
  const [state, setState] = useState<SimulationState>(EMPTY_STATE);
  // 线上流畅度的关键：轮询只拿关键帧，画布在两帧之间插值渲染。
  // 这里维护帧缓冲与自适应播放时钟（速率按帧到达节奏低通滤波），
  // 网络抖动只会轻微改变帧间隔，不会变成画面跳帧。
  const framesRef = useRef<FrameBuffer>({
    prev: null,
    curr: null,
    prevAt: 0,
    currAt: 0,
    rate: 0,
  });
  const [selectedVehicleId, setSelectedVehicleId] = useState<string | null>(null);
  const [backendOnline, setBackendOnline] = useState(false);
  const [message, setMessage] = useState("正在连接实时数据服务…");

  useEffect(() => {
    // 双地图并排用：iframe 带 ?run= 时，加载即把本实例的数据源切到指定运行
    // （GET /api/replay?run_dir=，服务端会校验路径在本仓库内）。失败不打断页面。
    if (!INITIAL_RUN_DIR) return;
    fetch(
      apiUrl(`${API_BASE}/api/replay?run_dir=${encodeURIComponent(INITIAL_RUN_DIR)}`),
      { cache: "no-store" },
    ).catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;
    // 车道几何是静态数据，成功取一次后不再重复拉取：双地图并排时，
    // 原来每 220ms 各拉一遍完整 scene（含全部车道坐标），大多是重复传输。
    // 切场景由 changeScene 自行更新，这里只负责首帧取一次。
    let sceneLoaded = false;

    async function load() {
      try {
        const needScene = !sceneLoaded;
        const requests = [
          ...(needScene
            ? [fetch(apiUrl(`${API_BASE}/api/scene`), { cache: "no-store" })]
            : []),
          fetch(apiUrl(`${API_BASE}/api/state`), { cache: "no-store" }),
        ];
        const responses = await Promise.all(requests);
        if (responses.some((response) => !response.ok)) {
          throw new Error("实时数据服务尚未就绪");
        }
        const payloads = await Promise.all(
          responses.map((response) => response.json()),
        );
        const statePayload = payloads[payloads.length - 1] as {
          state: SimulationState;
        };
        if (cancelled) return;
        if (needScene) {
          setScene((payloads[0] as { scene: SceneGeometry }).scene);
          sceneLoaded = true;
        }
        // 帧缓冲：time_s 推进了才算新关键帧；重复帧（暂停/轮询快于回放）
        // 不动播放时钟。速率样本做低通滤波，避免网络抖动导致播放忽快忽慢。
        const now = performance.now();
        const buf = framesRef.current;
        const incoming = statePayload.state;
        if (!buf.curr || incoming.time_s > buf.curr.time_s) {
          if (buf.curr) {
            const dtReal = Math.max((now - buf.currAt) / 1000, 0.05);
            const sample = (incoming.time_s - buf.curr.time_s) / dtReal;
            buf.rate = buf.rate > 0 ? buf.rate * 0.7 + sample * 0.3 : sample;
          }
          buf.prev = buf.curr;
          buf.prevAt = buf.currAt;
          buf.curr = incoming;
          buf.currAt = now;
        }
        setState(incoming);
        setBackendOnline(true);
        setMessage("");
        if (statePayload.state.status === "ready") {
          await fetch(apiUrl(`${API_BASE}/api/control?action=start`));
        }
      } catch (error) {
        if (cancelled) return;
        setBackendOnline(false);
        setMessage(
          error instanceof Error ? error.message : "无法连接实时数据服务",
        );
      } finally {
        // 回放 2x 速度约 250ms 推进一帧；150ms 轮询保证最多丢一帧，
        // 其余由画布插值补齐。请求体很小（几十辆车），不会明显增加流量。
        if (!cancelled) timer = window.setTimeout(load, 150);
      }
    }

    load();
    return () => {
      cancelled = true;
      if (timer) window.clearTimeout(timer);
    };
  }, []);

  const selectedVehicle = useMemo(
    () =>
      state.vehicles.find((vehicle) => vehicle.id === selectedVehicleId) ?? null,
    [selectedVehicleId, state.vehicles],
  );

  async function control(action: "pause" | "resume" | "stop") {
    try {
      const response = await fetch(
        apiUrl(`${API_BASE}/api/control?action=${action}`),
        { cache: "no-store" },
      );
      if (!response.ok) throw new Error("控制请求失败");
      const payload = (await response.json()) as { state: SimulationState };
      setState(payload.state);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "控制请求失败");
    }
  }

  async function changeScene(sceneId: string) {
    setMessage(`正在切换场景 ${sceneId}…`);
    try {
      const response = await fetch(
        apiUrl(`${API_BASE}/api/scene?scene=${encodeURIComponent(sceneId)}`),
        { cache: "no-store" },
      );
      const payload = (await response.json()) as {
        ok: boolean;
        error?: string;
        scene: SceneGeometry;
      };
      if (!response.ok || !payload.ok) {
        throw new Error(payload.error ?? "场景切换失败");
      }
      setScene(payload.scene);
      setSelectedVehicleId(null);
      await fetch(apiUrl(`${API_BASE}/api/control?action=start`), {
        cache: "no-store",
      });
      setMessage("");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "场景切换失败");
    }
  }

  const signal = state.traffic_lights[0];
  const sceneTitle =
    state.scene_id === "single_tls"
      ? "单路口信号场景"
      : state.scene_id === "single_test"
        ? "2×2 网格测试场景"
        : state.scene_id;

  return (
    <main className={`app-shell${DEMO_MODE ? " demo-mode" : ""}`}>
      {!DEMO_MODE && (
        <>
          <header className="topbar">
            <div>
              <p className="eyebrow">TEAM SKYBOUND · 交通仿真实验室</p>
              <h1>路口车流回放</h1>
            </div>
            <div className={`connection ${backendOnline ? "online" : "offline"}`}>
              <span />
              {backendOnline ? "实时通道已连接" : "实时通道未连接"}
            </div>
          </header>

          <section className="metric-row">
            <article>
              <span>仿真时间</span>
              <strong>{state.time_s.toFixed(0)}<small> s</small></strong>
            </article>
            <article>
              <span>在途车辆</span>
              <strong>{state.vehicle_count}<small> 辆</small></strong>
            </article>
            <article>
              <span>瞬时均速</span>
              <strong>
                {(state.current_mean_speed_ms * 3.6).toFixed(1)}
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
              <span className={`status-pill ${state.status}`}>
                {statusLabel(state.status)}
              </span>
              <span>{scene ? `${scene.lane_count} 条车道` : "等待场景"}</span>
            </div>
          </div>
          <div className="canvas-wrap">
            <TrafficCanvas
              scene={scene}
              state={state}
              selectedVehicleId={selectedVehicleId}
              onSelectVehicle={setSelectedVehicleId}
              focusRadius={DEMO_MODE ? 60 : undefined}
              frames={framesRef}
            />
            {!backendOnline && (
              <div className="offline-overlay">
                <strong>实时数据服务未连接</strong>
                <p>{message}</p>
                <p>请启动本地回放服务后刷新页面</p>
              </div>
            )}
          </div>
        </div>

        {!DEMO_MODE && (
        <aside className="side-panel">
          <section className="control-card">
            <p className="section-label">运行控制</p>
            <div className="button-row">
              <select
                value={state.scene_id}
                onChange={(event) => changeScene(event.target.value)}
                disabled={!backendOnline || state.status === "stopped"}
                aria-label="选择仿真场景"
              >
                <option value="single_tls">单路口信号</option>
                <option value="single_test">2×2 网格</option>
              </select>
              {state.status === "paused" ? (
                <button onClick={() => control("resume")}>继续运行</button>
              ) : (
                <button
                  className="secondary"
                  onClick={() => control("pause")}
                  disabled={!backendOnline || state.status === "error"}
                >
                  暂停
                </button>
              )}
              <button
                className="danger"
                onClick={() => control("stop")}
                disabled={
                  !backendOnline ||
                  state.status === "stopped" ||
                  state.status === "error"
                }
              >
                停止
              </button>
            </div>
            <p className="hint">
              {scene ? closestSceneCenter(scene) : "等待 SUMO 场景数据"}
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
              <p className="empty-selection">点击地图中的车辆查看实时状态</p>
            )}
          </section>
        </aside>
        )}
      </section>
    </main>
  );
}
