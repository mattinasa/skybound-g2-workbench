import { useEffect, useRef, useState, type MouseEvent } from "react";
import type { Point, SceneGeometry, SimulationState, Vehicle } from "./types";

interface Props {
  scene: SceneGeometry | null;
  state: SimulationState;
  selectedVehicleId: string | null;
  onSelectVehicle: (vehicleId: string | null) => void;
}

interface Transform {
  x: (value: number) => number;
  y: (value: number) => number;
  scale: number;
}

/** 浅色城市底图：配色对齐方案讨论稿的交互示意，保证车流与路面在小尺寸 iframe 里也看得清。 */
const COLORS = {
  ground: "#eaf1eb",
  block: "#dce8dd",
  blockTop: "#e8f0e8",
  curb: "#b6c8bd",
  asphalt: "#6f817a",
  laneMark: "#e3ece1",
  crosswalk: "#f7faf5",
  signalBox: "#f4f7f1",
  signalBorder: "#3d5a52",
};

const CAR_COLORS = ["#e0a15c", "#eef1e8", "#7f9fb0", "#6f9a86", "#d9a06a"];

function createTransform(
  scene: SceneGeometry,
  width: number,
  height: number,
): Transform {
  const margin = 42;
  const bounds = scene.bounds;
  const mapWidth = Math.max(1, bounds.max_x - bounds.min_x);
  const mapHeight = Math.max(1, bounds.max_y - bounds.min_y);
  const scale = Math.min(
    (width - margin * 2) / mapWidth,
    (height - margin * 2) / mapHeight,
  );
  const offsetX = (width - mapWidth * scale) / 2;
  const offsetY = (height - mapHeight * scale) / 2;
  return {
    x: (value: number) => offsetX + (value - bounds.min_x) * scale,
    y: (value: number) => height - (offsetY + (value - bounds.min_y) * scale),
    scale,
  };
}

/** 标准车道 3.2 m，按显示比例适度放大；小画布里也要能分辨车身与斑马线。 */
function lanePixelWidth(scale: number): number {
  return Math.max(8, Math.min(18, 3.2 * scale * 4));
}

function tracePath(
  context: CanvasRenderingContext2D,
  shape: Point[],
  transform: Transform,
) {
  if (shape.length < 2) return;
  context.beginPath();
  shape.forEach(([x, y], index) => {
    if (index === 0) context.moveTo(transform.x(x), transform.y(y));
    else context.lineTo(transform.x(x), transform.y(y));
  });
}

/** 街区底纹：先铺地面色块，随后道路会压在上面，形成「路在街区之间」的观感。 */
function drawBlocks(context: CanvasRenderingContext2D, w: number, h: number) {
  for (let x = 18; x < w - 20; x += 78) {
    for (let y = 16; y < h - 18; y += 70) {
      const variant = (Math.floor(x / 78) + Math.floor(y / 70)) % 3;
      const bw = 34 + variant * 3;
      const bh = 26 + (variant % 2) * 4;
      context.fillStyle = COLORS.block;
      context.fillRect(x, y, bw, bh);
      context.fillStyle = COLORS.blockTop;
      context.fillRect(x + 5, y + 5, bw - 15, bh - 14);
    }
  }
}

/**
 * 一个进口道的人行横道 + 停止线，位置按真实米数换算，与 SUMO 停车点对齐。
 *
 * 数据依据（demo/compare/actuated 的 net + fcd 实测）：
 * - 路口 A0 在 (200,200)，每条进口道 lane 末端距中心 10.4 m；
 * - 红灯停车时车头在距中心 11.4 m（直线 12.4 m），即车头压在停止线处。
 * 故停止线画在 11.4 m。之前用 lanePx 的像素倍数（≈24 m）定位，
 * 比真实停止线远了一倍多，看起来像「车开过停止线停在路口中间」。
 *
 * 条纹方向依 GB 5768.3-2009 §4.9：人行横道整体与道路中心线垂直，
 * 但「其条纹应与道路中心线平行」——每条白条顺车流方向（dx,dy），
 * 多条白条沿横跨路面方向（nx,ny）并排。之前画反了。
 */
function drawCrosswalk(
  context: CanvasRenderingContext2D,
  cx: number,
  cy: number,
  dx: number,
  dy: number,
  scale: number,
  lanePx: number,
) {
  const nx = -dy;
  const ny = dx;
  const meters = (value: number) => value * scale;

  // 停止线：车头停车位置，距路口中心 11.4 m
  const stop = meters(11.4);
  // 人行横道在停止线外侧（远离路口），纵深 4 m；条纹顺着车流铺开
  const crossNear = meters(12.0);
  const stripeLen = Math.max(10, meters(4)); // 沿车流方向：白条长边
  const stripeW = Math.max(3, meters(0.5)); // 横跨方向：单条白条宽度
  const gap = Math.max(3, meters(0.6));
  const pitch = stripeW + gap;
  const halfSpan = lanePx * 1.05; // 横跨路面宽度，两端不超出路缘
  const count = Math.max(3, Math.floor((halfSpan * 2) / pitch));

  context.save();
  context.lineCap = "butt";
  context.strokeStyle = COLORS.crosswalk;
  context.lineWidth = stripeW;
  for (let i = 0; i < count; i += 1) {
    // off 沿横跨路面方向排开；每条白条沿车流方向延伸 stripeLen
    const off = (i - (count - 1) / 2) * pitch;
    const sx = cx + nx * off;
    const sy = cy + ny * off;
    context.beginPath();
    context.moveTo(sx + dx * crossNear, sy + dy * crossNear);
    context.lineTo(sx + dx * (crossNear + stripeLen), sy + dy * (crossNear + stripeLen));
    context.stroke();
  }
  // 停止线：横跨整条路面的一条细白线，恰在车头停车处
  context.strokeStyle = "rgba(247, 250, 245, 0.9)";
  context.lineWidth = 2;
  context.beginPath();
  context.moveTo(cx + dx * stop - nx * halfSpan, cy + dy * stop - ny * halfSpan);
  context.lineTo(cx + dx * stop + nx * halfSpan, cy + dy * stop + ny * halfSpan);
  context.stroke();
  context.restore();
}

function signalColor(state: string): string {
  const first = state.charAt(0);
  if (first === "G" || first === "g") return "#54b383";
  if (first === "y" || first === "Y") return "#e6b94a";
  if (first === "r" || first === "R") return "#cc7166";
  return "#8aa89b";
}

function drawSignal(
  context: CanvasRenderingContext2D,
  x: number,
  y: number,
  color: string,
) {
  context.save();
  context.fillStyle = COLORS.signalBox;
  context.strokeStyle = COLORS.signalBorder;
  context.lineWidth = 1;
  context.beginPath();
  context.roundRect(x - 6, y - 6, 12, 12, 2.5);
  context.fill();
  context.stroke();
  context.shadowColor = color;
  context.shadowBlur = 8;
  context.fillStyle = color;
  context.beginPath();
  context.arc(x, y, 3.1, 0, Math.PI * 2);
  context.fill();
  context.restore();
}

function bodyColor(vehicle: Vehicle): string {
  // 缓行 / 排队车辆统一用暖红，方便一眼看出拥堵位置
  if (vehicle.speed_ms < 1.5) return "#d9735f";
  let hash = 0;
  for (const ch of vehicle.id) hash = (hash * 31 + ch.charCodeAt(0)) >>> 0;
  return CAR_COLORS[hash % CAR_COLORS.length];
}

/** 俯视小汽车：车身 + 前后风挡 + 车灯，比原来一个色块更像车。 */
function drawVehicle(
  context: CanvasRenderingContext2D,
  vehicle: Vehicle,
  transform: Transform,
  selected: boolean,
) {
  // SUMO 的 (x,y) 是前保险杠中心（TraCI getPosition 官方定义），不是车身中心。
  // 红灯排队时车头正好压在停止线上；若把车身中心放在该点，车会看起来越过停止线
  // 半个车身、停在路口里。因此先把车身中心沿航向反方向回退半个车长。
  const heading = ((vehicle.angle_deg - 90) * Math.PI) / 180;
  const length = 15;
  const width = 8;
  const x = transform.x(vehicle.x) - (Math.cos(heading) * length) / 2;
  const y = transform.y(vehicle.y) - (Math.sin(heading) * length) / 2;
  context.save();
  context.translate(x, y);
  // SUMO 的 angle 以正北(＋y)为 0、顺时针递增（由 FCD 逐帧位移实测）。
  // 画布 y 轴向下且车头画在局部 +x，故需先 -90° 才能把车头对齐实际航向：
  // 0=北→车头朝上，90=东→朝右，180=南→朝下，270=西→朝左。
  context.rotate(heading);

  context.shadowColor = "rgba(24, 48, 38, 0.35)";
  context.shadowBlur = 4;
  context.shadowOffsetY = 1;
  context.fillStyle = selected ? "#f6c14b" : bodyColor(vehicle);
  context.beginPath();
  context.roundRect(-length / 2, -width / 2, length, width, 2.2);
  context.fill();
  context.shadowBlur = 0;
  context.shadowOffsetY = 0;

  // 前 / 后风挡
  context.fillStyle = "rgba(32, 58, 52, 0.72)";
  context.beginPath();
  context.roundRect(length * 0.03, -width * 0.34, length * 0.25, width * 0.68, 1);
  context.fill();
  context.beginPath();
  context.roundRect(-length * 0.29, -width * 0.34, length * 0.25, width * 0.68, 1);
  context.fill();

  // 车头灯 / 尾灯
  context.fillStyle = "#fff3c4";
  context.fillRect(length / 2 - 1.4, -width / 2 + 0.8, 1.4, 1.6);
  context.fillRect(length / 2 - 1.4, width / 2 - 2.4, 1.4, 1.6);
  context.fillStyle = "#c6534a";
  context.fillRect(-length / 2, -width / 2 + 0.8, 1.2, 1.6);
  context.fillRect(-length / 2, width / 2 - 2.4, 1.2, 1.6);

  if (selected) {
    context.strokeStyle = "#ffffff";
    context.lineWidth = 1.6;
    context.beginPath();
    context.roundRect(-length / 2 - 1, -width / 2 - 1, length + 2, width + 2, 2.6);
    context.stroke();
  }
  context.restore();
}

/**
 * 每条道路只画 1 条中央虚线（分隔对向车流）。
 * 单路口的一条臂含「进口 + 出口」两条 edge、每条 edge 2 车道，
 * 若按车道或按 edge 画线，一条路就会出现 2～4 条虚线。
 * 这里把外部车道按走向 + 垂直坐标聚类，一簇就是一条完整道路，
 * 取簇内车道横向坐标的平均值作为路中线：正好落在对向车流之间的空隙，
 * 车不会压线，且条数与方案讨论稿的示意一致（一条路一条虚线）。
 */
function roadCenterLines(lanes: SceneGeometry["lanes"]): Point[][] {
  interface Entry {
    value: number;
    points: Point[];
  }
  const horizontal: Entry[] = [];
  const vertical: Entry[] = [];
  for (const [id, lane] of Object.entries(lanes)) {
    if (id.startsWith(":")) continue; // 路口内部连接段不画
    const shape = lane.shape;
    if (shape.length < 2) continue;
    const first = shape[0];
    const last = shape[shape.length - 1];
    const isHorizontal =
      Math.abs(last[0] - first[0]) >= Math.abs(last[1] - first[1]);
    let sum = 0;
    for (const p of shape) sum += isHorizontal ? p[1] : p[0];
    (isHorizontal ? horizontal : vertical).push({
      value: sum / shape.length,
      points: shape,
    });
  }

  const lines: Point[][] = [];
  const groups = [
    { entries: horizontal, isHorizontal: true },
    { entries: vertical, isHorizontal: false },
  ];
  for (const group of groups) {
    const sorted = [...group.entries].sort((a, b) => a.value - b.value);
    let minStep = Infinity;
    for (let i = 1; i < sorted.length; i += 1) {
      const step = sorted[i].value - sorted[i - 1].value;
      if (step > 1e-6 && step < minStep) minStep = step;
    }
    if (!Number.isFinite(minStep)) minStep = 3.2;
    const tolerance = Math.max(minStep * 2.2, 0.5);

    let cluster: Entry[] = [];
    const flush = () => {
      if (!cluster.length) return;
      const pts = cluster.flatMap((entry) => entry.points);
      if (group.isHorizontal) {
        const xs = pts.map((p) => p[0]);
        const ys = pts.map((p) => p[1]);
        const y = ys.reduce((s, v) => s + v, 0) / ys.length;
        lines.push([[Math.min(...xs), y], [Math.max(...xs), y]]);
      } else {
        const xs = pts.map((p) => p[0]);
        const ys = pts.map((p) => p[1]);
        const x = xs.reduce((s, v) => s + v, 0) / xs.length;
        lines.push([[x, Math.min(...ys)], [x, Math.max(...ys)]]);
      }
      cluster = [];
    };
    for (const entry of sorted) {
      if (
        cluster.length &&
        entry.value - cluster[cluster.length - 1].value > tolerance
      ) {
        flush();
      }
      cluster.push(entry);
    }
    flush();
  }
  return lines;
}

/** 只取路网内部的路口：边界节点不画斑马线，避免四周出现半截条纹。 */
function innerJunctions(scene: SceneGeometry): Array<{ x: number; y: number }> {
  const b = scene.bounds;
  const spanX = Math.max(1, b.max_x - b.min_x);
  const spanY = Math.max(1, b.max_y - b.min_y);
  const inner = (scene.junctions ?? []).filter(
    (j) =>
      j.x > b.min_x + spanX * 0.12 &&
      j.x < b.max_x - spanX * 0.12 &&
      j.y > b.min_y + spanY * 0.12 &&
      j.y < b.max_y - spanY * 0.12,
  );
  if (inner.length) return inner;
  return [
    { x: (b.min_x + b.max_x) / 2, y: (b.min_y + b.max_y) / 2 },
  ];
}

export default function TrafficCanvas({
  scene,
  state,
  selectedVehicleId,
  onSelectVehicle,
}: Props) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [size, setSize] = useState({ width: 800, height: 520 });
  const frameRef = useRef<{ transform: Transform | null }>({ transform: null });

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const observer = new ResizeObserver(([entry]) => {
      setSize({
        width: Math.max(320, Math.floor(entry.contentRect.width)),
        height: Math.max(320, Math.floor(entry.contentRect.height)),
      });
    });
    observer.observe(canvas);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    const canvas = canvasRef.current;
    const context = canvas?.getContext("2d");
    if (!canvas || !context || !scene) return;

    const dpr = window.devicePixelRatio || 1;
    canvas.width = size.width * dpr;
    canvas.height = size.height * dpr;
    canvas.style.width = `${size.width}px`;
    canvas.style.height = `${size.height}px`;
    context.setTransform(dpr, 0, 0, dpr, 0, 0);
    context.clearRect(0, 0, size.width, size.height);
    context.lineCap = "round";
    context.lineJoin = "round";

    context.fillStyle = COLORS.ground;
    context.fillRect(0, 0, size.width, size.height);
    drawBlocks(context, size.width, size.height);

    const transform = createTransform(scene, size.width, size.height);
    frameRef.current.transform = transform;
    const lanePx = lanePixelWidth(transform.scale);
    const allLanes = Object.entries(scene.lanes);
    const centerLines = roadCenterLines(scene.lanes);

    // 1) 路缘：所有车道外扩一圈，相邻车道合并成连续路面
    context.strokeStyle = COLORS.curb;
    context.lineWidth = lanePx + 5;
    for (const [, lane] of allLanes) {
      tracePath(context, lane.shape, transform);
      context.stroke();
    }
    // 2) 沥青
    context.strokeStyle = COLORS.asphalt;
    context.lineWidth = lanePx;
    for (const [, lane] of allLanes) {
      tracePath(context, lane.shape, transform);
      context.stroke();
    }
    // 3) 道路中央虚线：每条道路一条，分隔对向车流
    context.strokeStyle = COLORS.laneMark;
    context.lineWidth = 1.2;
    context.setLineDash([10, 10]);
    for (const line of centerLines) {
      tracePath(context, line, transform);
      context.stroke();
    }
    context.setLineDash([]);

    // 4) 路口斑马线 + 停止线
    const centers = innerJunctions(scene).slice(0, 16);
    for (const j of centers) {
      const cx = transform.x(j.x);
      const cy = transform.y(j.y);
      for (const [dx, dy] of [
        [1, 0],
        [-1, 0],
        [0, 1],
        [0, -1],
      ] as const) {
        drawCrosswalk(context, cx, cy, dx, dy, transform.scale, lanePx);
      }
    }

    // 5) 信号灯：当前相位取第一组，色点带光晕
    const lightColor = signalColor(state.traffic_lights[0]?.state ?? "");
    for (const j of centers) {
      drawSignal(context, transform.x(j.x), transform.y(j.y), lightColor);
    }

    // 6) 车辆
    for (const vehicle of state.vehicles) {
      drawVehicle(
        context,
        vehicle,
        transform,
        vehicle.id === selectedVehicleId,
      );
    }
  }, [scene, state, selectedVehicleId, size]);

  function handleClick(event: MouseEvent<HTMLCanvasElement>) {
    if (!scene) return;
    const canvas = canvasRef.current;
    const transform = frameRef.current.transform;
    if (!canvas || !transform) return;
    const rect = canvas.getBoundingClientRect();
    const px = event.clientX - rect.left;
    const py = event.clientY - rect.top;
    let nearest: Vehicle | null = null;
    let nearestDistance = 16;
    for (const vehicle of state.vehicles) {
      const distance = Math.hypot(
        transform.x(vehicle.x) - px,
        transform.y(vehicle.y) - py,
      );
      if (distance < nearestDistance) {
        nearest = vehicle;
        nearestDistance = distance;
      }
    }
    onSelectVehicle(nearest?.id ?? null);
  }

  return (
    <canvas
      ref={canvasRef}
      className="traffic-canvas"
      onClick={handleClick}
      aria-label="SUMO 车辆与信号实时地图"
    />
  );
}
