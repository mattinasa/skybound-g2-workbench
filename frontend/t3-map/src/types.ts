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
  /** 路口中心，供斑马线 / 停止线 / 信号灯落点使用；旧版服务可能不带。 */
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
