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

/** 占道施工事件标注（父页面通过 postMessage 注入，随新轨迹一起下发）。 */
export interface WorkzoneMarker {
  edge: string;
  alias: string;
  side: string;
  /** SUMO 路网坐标（与 fcd 车辆同坐标系），事件标注中心点（兼容旧矩形兜底）。 */
  x: number;
  y: number;
  start_s: number;
  end_s: number;
  label: string;
  /**
   * 受影响的真实车道 id 列表。父页面从 scene.lanes 里按 edge 前缀解析后下发；
   * 前端据此取每条车道的 shape，沿整条车道、按单车道宽度绘制橙色区域，
   * 而不是画一个固定尺寸矩形把同向两条车道一起盖住。
   */
  lane_ids?: string[];
  /** 单车道宽度（米），从同向车道中心距推算；默认 3.2 m。 */
  lane_width_m?: number;
  /** 控制方式：closed 封闭车道 / speed_limit 分时段限速。 */
  control?: "closed" | "speed_limit";
  /** 每条受影响车道的限速值 m/s（speed_limit 时用于参数说明）。 */
  lane_speeds_ms?: number[];
  /** 事件起止时刻的语义描述（用于说明「关闭」是静态几何、「限速」是分时段）。 */
  scope_note?: string;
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
