export type Point = [number, number];

export interface LaneGeometry {
  shape: Point[];
  length_m: number;
}

export interface JunctionGeometry {
  id: string;
  x: number;
  y: number;
}

export interface SceneGeometry {
  lane_count: number;
  lanes: Record<string, LaneGeometry>;
  traffic_light_ids: string[];
  /** 路口中心，供停止线 / 信号灯落点使用；旧版服务可能不带。 */
  junctions?: JunctionGeometry[];
  bounds: {
    min_x: number;
    min_y: number;
    max_x: number;
    max_y: number;
  };
  source: string;
}

export interface Vehicle {
  id: string;
  x: number;
  y: number;
  speed_ms: number;
  angle_deg: number;
}

export interface TrafficLight {
  id: string;
  phase: number;
  state: string;
}

export interface SimulationState {
  status:
    | "starting"
    | "switching"
    | "ready"
    | "running"
    | "paused"
    | "stopping"
    | "stopped"
    | "finished"
    | "error";
  scene_id: string;
  time_s: number;
  vehicle_count: number;
  vehicles: Vehicle[];
  traffic_lights: TrafficLight[];
  current_mean_speed_ms: number;
  error: string | null;
}

/** 前端插值播放的帧缓冲：网络只传关键帧（/api/state 轮询），
 * 渲染端在相邻两帧之间按自适应播放时钟线性插值，把网络抖动
 * 吸收成平滑运动——对齐本地全量数据预览的流畅观感，消除"掉帧"。 */
export interface FrameBuffer {
  /** 上一关键帧；首帧前为 null（无插值，直接画 curr）。 */
  prev: SimulationState | null;
  /** 当前关键帧。 */
  curr: SimulationState | null;
  /** prev/curr 到达时刻（performance.now() 毫秒）。 */
  prevAt: number;
  currAt: number;
  /** 自适应播放速率 = 仿真秒/真实秒，按帧到达节奏低通滤波，抗网络抖动。 */
  rate: number;
}
