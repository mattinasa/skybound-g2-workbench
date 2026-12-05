import type {
  SceneGeometry,
  SimulationState,
  TrafficLight,
  Vehicle,
} from "./types";

/** 后端 /api/replay/{case_id} 与 public/presets/*.json 共用的数据结构。 */
export interface PlaybackFrame {
  time_s: number;
  vehicles: Vehicle[];
  vehicle_count: number;
  traffic_lights: TrafficLight[];
  current_mean_speed_ms: number;
}

export interface ReplayBundle {
  ok?: boolean;
  case_id: string;
  scene_id: string;
  scene: SceneGeometry;
  duration_s: number;
  frame_count: number;
  frames: PlaybackFrame[];
  source?: "live" | "preset" | "replay";
}

/** 播放控制器：所有高频状态放在 ref 里，rAF 直接改，不触发 React 重渲染。 */
export interface PlaybackController {
  data: ReplayBundle | null;
  /** 当前播放头，单位：仿真秒。 */
  time: number;
  /** 0.5 / 1 / 2 / 4。 */
  speed: number;
  playing: boolean;
  /** 上一次推进播放头的时间戳（performance.now()）。 */
  lastRealAt: number;
}

export function createController(): PlaybackController {
  return { data: null, time: 0, speed: 1, playing: false, lastRealAt: 0 };
}

/** 后端原始数据 → 统一结构；同时兼容 /api/replay/compare 的 cases 包裹。 */
export function normalizeBundle(
  raw: unknown,
  caseId: string,
  source: "live" | "preset",
): ReplayBundle | null {
  if (!raw || typeof raw !== "object") return null;
  const outer = raw as Record<string, unknown>;
  const picked = (
    (outer.cases as Record<string, unknown> | undefined)?.[caseId] ?? outer
  ) as Record<string, unknown>;
  const frames = Array.isArray(picked.frames) ? picked.frames : [];
  if (frames.length === 0) return null;
  const scene = picked.scene as SceneGeometry | undefined;
  if (!scene || !scene.lanes) return null;
  const duration =
    typeof picked.duration_s === "number"
      ? picked.duration_s
      : (frames[frames.length - 1] as PlaybackFrame).time_s;
  return {
    ok: true,
    case_id: caseId,
    scene_id: String(picked.scene_id ?? caseId),
    scene,
    duration_s: duration,
    frame_count: frames.length,
    frames: frames as PlaybackFrame[],
    source,
  };
}

/** 找到 time 左侧最近的帧下标（time 落在首帧前返回 0）。 */
function frameIndexAt(frames: PlaybackFrame[], time: number): number {
  let lo = 0;
  let hi = frames.length - 1;
  if (time <= frames[0].time_s) return 0;
  if (time >= frames[hi].time_s) return hi;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (frames[mid].time_s <= time) lo = mid;
    else hi = mid - 1;
  }
  return lo;
}

/**
 * 在相邻两秒 (t0, t1) 之间按同一 vehicle_id 对 (x, y) 做线性插值。
 * 航向走最短路径，避免 350°→10° 反向转一圈；信号灯是离散量，保持 t0 状态。
 */
export function sampleBundle(bundle: ReplayBundle, time: number): SimulationState {
  const frames = bundle.frames;
  const i = frameIndexAt(frames, time);
  const a = frames[i];
  const b = frames[Math.min(i + 1, frames.length - 1)];
  const span = b.time_s - a.time_s;
  const alpha =
    span > 0 ? Math.max(0, Math.min(1, (time - a.time_s) / span)) : 0;

  let vehicles: Vehicle[];
  if (alpha <= 0 || a === b) {
    vehicles = a.vehicles;
  } else {
    const before = new Map(a.vehicles.map((v) => [v.id, v]));
    vehicles = b.vehicles.map((v) => {
      const prev = before.get(v.id);
      if (!prev) return v;
      let da = v.angle_deg - prev.angle_deg;
      if (da > 180) da -= 360;
      if (da < -180) da += 360;
      return {
        ...v,
        x: prev.x + (v.x - prev.x) * alpha,
        y: prev.y + (v.y - prev.y) * alpha,
        angle_deg: prev.angle_deg + da * alpha,
      };
    });
  }

  return {
    status: "running",
    scene_id: bundle.scene_id,
    time_s: time,
    vehicle_count: b.vehicle_count,
    vehicles,
    traffic_lights: a.traffic_lights,
    current_mean_speed_ms: b.current_mean_speed_ms,
    error: null,
  };
}

/** 从 ?api=/left 推断案例；工作台默认取 actuated。 */
export function caseFromApi(apiBase: string): string {
  const match = apiBase.match(/\/(left|right)\/?$/);
  if (match) return match[1] === "left" ? "actuated" : "static";
  const fromUrl = new URLSearchParams(window.location.search).get("case");
  return fromUrl || "actuated";
}

export function formatClock(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds));
  const mm = Math.floor(safe / 60);
  const ss = safe % 60;
  return `${String(mm).padStart(2, "0")}:${String(ss).padStart(2, "0")}`;
}
