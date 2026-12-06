import { useEffect, useRef, useState, type CSSProperties, type MouseEvent as ReactMouseEvent, type RefObject } from "react";
import type { FrameBuffer, Point, SceneGeometry, SimulationState, Vehicle, WorkzoneMarker } from "./types";
import { sampleBundle, type PlaybackController } from "./playback";

interface Props {
  scene: SceneGeometry | null;
  state: SimulationState;
  selectedVehicleId: string | null;
  onSelectVehicle: (vehicleId: string | null) => void;
  /** 演示模式聚焦路口的半径(米)：小尺寸 iframe 里只看路口附近，车与车道才看得清。
   *  不传则显示整张路网(工作台全图模式)。 */
  focusRadius?: number;
  /** 帧缓冲（App 维护）：提供相邻两关键帧与播放时钟，画布据此逐帧插值，
   *  网络轮询的间隔抖动不会变成画面跳帧。不传则直接画 state（工作台/旧行为）。 */
  frames?: RefObject<FrameBuffer | null>;
  /** 一次性加载的回放控制器：rAF 每帧本地采样插值，零 HTTP 轮询。 */
  playbackRef?: RefObject<PlaybackController>;
  /** 占道施工标注：事件时间窗内在对应进口道高亮 🚧。 */
  workzone?: WorkzoneMarker | null;
  /** 无人机巡检示意：开启后在路口上方画四旋翼与扫描圈。 */
  droneOn?: boolean;
}

interface Transform {
  x: (value: number) => number;
  y: (value: number) => number;
  scale: number;
}

/** 视口：滚轮缩放 + 拖拽平移。zoom=1 即默认自适应视野。 */
interface Viewport {
  zoom: number;
  panX: number;
  panY: number;
}
const DEFAULT_VIEW: Viewport = { zoom: 1, panX: 0, panY: 0 };
const MIN_ZOOM = 0.4;
const MAX_ZOOM = 8;
const clampZoom = (v: number) => Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, v));

/** 浅色城市底图：配色对齐方案讨论稿的交互示意，保证车流与路面在小尺寸 iframe 里也看得清。 */
const COLORS = {
  ground: "#eaf1eb",
  block: "#dce8dd",
  blockTop: "#e8f0e8",
  curb: "#b6c8bd",
  asphalt: "#6f817a",
  laneMark: "#e3ece1",
  signalBox: "#f4f7f1",
  signalBorder: "#3d5a52",
};

/** netconvert 生成的边界桩节点：位于路网四周、并非真实路口。
 *  单路口场景里它们是 bottom0/top0/left0/right0；2x2 网格的 A0/A1/B0/B1
 *  是真实路口，不在此列。视野判定与 innerJunctions 共用这一份定义。 */
const BOUNDARY_JUNCTION_ID = /^(bottom|top|left|right)\d+$/i;

const CAR_COLORS = ["#e0a15c", "#eef1e8", "#7f9fb0", "#6f9a86", "#d9a06a"];

function createTransform(
  scene: SceneGeometry,
  width: number,
  height: number,
  focusRadius?: number,
  view: Viewport = DEFAULT_VIEW,
): Transform {
  const margin = 42;
  const full = scene.bounds;
  // 演示模式：以路口(路网中心)为焦点，只显示 ±focusRadius 的范围。
  // 400m 路网塞进 430px iframe 时车道只有约 2.8px，车画不开、并排车会重叠；
  // 聚焦 ±60m 后车道间距拉到约 11px，车按真实比例画也不重叠。
  let bounds = full;
  if (focusRadius && focusRadius > 0) {
    // 真实路口 = 排除 netconvert 边界桩(bottom0/top0/left0/right0 等)。
    // 单路口只有 1 个 -> 保持 ±focusRadius 聚焦，行为不变；
    // N×N 网格有 ≥2 个 -> 按全部真实路口的包围盒自动放大视野，覆盖整个网格。
    // 早期用「距 bounds 10%」坐标 padding 判定，2x2 网格的四个角
    // (0,0)/(0,300)/(300,0)/(300,300) 会被全部误判成边界淘汰，视野于是
    // 锁死在几何中心 (150,150)：现状图只剩中间空地、看不出环路骨架，
    // 新开支路图也只剩半截对角路。改为按 id 排除后与 innerJunctions 同源。
    const real = (scene.junctions ?? []).filter(
      (j) => !BOUNDARY_JUNCTION_ID.test(j.id),
    );
    if (real.length > 1) {
      const ix = real.map((j) => j.x);
      const iy = real.map((j) => j.y);
      const jx0 = Math.min(...ix), jx1 = Math.max(...ix);
      const jy0 = Math.min(...iy), jy1 = Math.max(...iy);
      const r = Math.max(focusRadius,
        (jx1 - jx0) / 2 + 60, (jy1 - jy0) / 2 + 60);
      const cx = (jx0 + jx1) / 2;
      const cy = (jy0 + jy1) / 2;
      bounds = {
        min_x: cx - r, max_x: cx + r,
        min_y: cy - r, max_y: cy + r,
      };
    } else {
      const cx = real.length ? real[0].x : (full.min_x + full.max_x) / 2;
      const cy = real.length ? real[0].y : (full.min_y + full.max_y) / 2;
      bounds = {
        min_x: cx - focusRadius, max_x: cx + focusRadius,
        min_y: cy - focusRadius, max_y: cy + focusRadius,
      };
    }
  }
  const mapWidth = Math.max(1, bounds.max_x - bounds.min_x);
  const mapHeight = Math.max(1, bounds.max_y - bounds.min_y);
  const scale = Math.min(
    (width - margin * 2) / mapWidth,
    (height - margin * 2) / mapHeight,
  );
  const offsetX = (width - mapWidth * scale) / 2;
  const offsetY = (height - mapHeight * scale) / 2;
  // 以画布中心为锚叠加缩放与平移：坐标、车道宽、车身尺寸全部随 zoom 一致变化。
  const cx = width / 2;
  const cy = height / 2;
  const z = view.zoom;
  return {
    x: (value: number) =>
      (offsetX + (value - bounds.min_x) * scale - cx) * z + cx + view.panX,
    y: (value: number) =>
      (height - (offsetY + (value - bounds.min_y) * scale) - cy) * z + cy + view.panY,
    scale: scale * z,
  };
}

/** 标准车道 3.2 m，按显示比例适度放大；小画布里也要能分辨车身与标线。 */
function lanePixelWidth(scale: number): number {
  return Math.max(8, Math.min(20, 3.2 * scale * 4));
}

/**
 * 相邻两关键帧之间按 alpha 线性插值车辆位置与航向。
 * 角度走最短路径（处理 350°→10° 跨环绕）；新车直接用当前帧位置。
 * 消失的车（到达目的地）不画——与仿真一致。
 */
function interpolateVehicles(
  prev: SimulationState,
  curr: SimulationState,
  alpha: number,
): Vehicle[] {
  if (alpha >= 1) return curr.vehicles;
  const prevById = new Map(prev.vehicles.map((v) => [v.id, v]));
  return curr.vehicles.map((vehicle) => {
    const before = prevById.get(vehicle.id);
    if (!before) return vehicle;
    let da = vehicle.angle_deg - before.angle_deg;
    if (da > 180) da -= 360;
    if (da < -180) da += 360;
    return {
      ...vehicle,
      x: before.x + (vehicle.x - before.x) * alpha,
      y: before.y + (vehicle.y - before.y) * alpha,
      angle_deg: before.angle_deg + da * alpha,
    };
  });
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
 * 一个进口道的停止线：位置按「真实车道末端 + 车头余量」动态换算。
 *
 * FCD 实测（两种路网、四个进口道一致）：红灯静止车头(FCD 坐标 = 前保险杠中心)
 * 全部精确停在「进口车道末端 + 1.0 m」(沿远离路口方向)。
 *   - single_tls 1x1：车道末端距中心 10.4 m -> 车头 11.4 m（125 样本）
 *   - netgenerate 3x3 网格：车道末端距中心 7.2 m -> 车头 8.2 m（1936 静止组）
 * 旧版把 11.4 m 写死，套到网格上停止线会落到车后 3.2 m；车身中心
 * (车头沿航向回退 2.5 m ≈ 10.7 m) 正好压在 11.4 m 线上，看起来「压线一半」。
 *
 * 现在 stopM 由 stopLineDistances() 从 scene.lanes 的真实 shape 端点推导，
 * 不再依赖任何路网专属常量：2x2/3x3/4x4/单路口/导入路网都自动适配。
 *
 * 本场景是纯机动车仿真（FCD/tripinfo 无行人数据），不绘制人行横道：
 * 斑马线只是装饰、不参与仿真，且会在路口交叉区堆成网格、两端接不到路缘，
 * 与停止线位置也冲突。停止线横跨整条进口道，两端压到路缘。
 */
function drawStopLine(
  context: CanvasRenderingContext2D,
  cx: number,
  cy: number,
  dx: number,
  dy: number,
  scale: number,
  lanePx: number,
  stopM: number,
) {
  const nx = -dy;
  const ny = dx;
  const meters = (value: number) => value * scale;

  // 沿进口道轴向距路口中心的距离(米)，由真实 lane 几何推导后传入
  const stop = meters(stopM);
  // 横跨整个进口道：车道中心跨距 4.6 m + 单车道显示宽度的一半，
  // 两端正好压到路缘；两种路网的车道横向布局一致(1.6/4.8 m，间距 3.2 m)。
  // 不能用被 clamp 的 lanePx 单独当半宽。
  const halfSpan = meters(4.6) + lanePx / 2;

  context.save();
  context.lineCap = "butt";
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

/**
 * 占道施工标注：按**受影响的真实车道几何**画橙色警示区 + 🚧 标签。
 *
 * 父页面下发 marker.lane_ids（影响哪些车道）与 lane_width_m（单车道宽），
 * 前端从 scene.lanes 取每条车道的 shape，沿整条车道生成带宽多边形：
 *   - 沙盘 construction：只把 top0A0_0 一条车道限速 0.1 m/s 等效封闭，
 *     便只画这一条、宽 3.2m、沿整条 189.6m 车道，不误盖同向仍在通行的
 *     top0A0_1；
 *   - 实时仿真：variableSpeedSign 作用于该进口的全部车道，便全部都画。
 * 旧实现画一个 26m x 7.2m 的固定矩形：既只盖住进口道一小截，7.2m 宽
 * 又把同向两条 3.2m 车道一起盖住，与真实控制范围不符。
 * 只在 [start_s, end_s] 显示，随播放头显隐；x/y 仅作 🚧 标签锚点。
 */
function drawWorkzone(
  context: CanvasRenderingContext2D,
  marker: WorkzoneMarker,
  transform: Transform,
  timeS: number,
  scene: SceneGeometry | null,
) {
  if (timeS < marker.start_s || timeS > marker.end_s) return;
  const cx = transform.x(marker.x);
  const cy = transform.y(marker.y);
  const meter = transform.scale;
  const laneWidthM = marker.lane_width_m ?? 3.2;
  const halfM = laneWidthM / 2;

  // 1) 由真实车道 shape 生成带宽多边形（SUMO 坐标算角点后投影到画布）。
  //    lane_ids 优先由服务端下发；实时仿真的 marker 只有 edge，则按 edge
  //    前缀从 scene.lanes 推出该进口的全部车道（VSS 作用于全部车道）。
  const polys: Point[][] = [];
  let laneIds = marker.lane_ids ?? [];
  if (!laneIds.length && scene && marker.edge) {
    const prefix = marker.edge + "_";
    laneIds = Object.keys(scene.lanes).filter(
      (id) => !id.startsWith(":") && id.startsWith(prefix),
    );
  }
  if (scene && laneIds.length) {
    for (const id of laneIds) {
      const shape = scene.lanes[id]?.shape;
      if (!shape || shape.length < 2) continue;
      const left: Point[] = [];
      const right: Point[] = [];
      for (let i = 0; i < shape.length; i++) {
        const p = shape[i];
        const a = shape[Math.max(0, i - 1)];
        const b = shape[Math.min(shape.length - 1, i + 1)];
        const dx = b[0] - a[0];
        const dy = b[1] - a[1];
        const len = Math.hypot(dx, dy) || 1;
        const nx = (-dy / len) * halfM;
        const ny = (dx / len) * halfM;
        left.push([transform.x(p[0] + nx), transform.y(p[1] + ny)]);
        right.push([transform.x(p[0] - nx), transform.y(p[1] - ny)]);
      }
      polys.push([...left, ...right.reverse()]);
    }
  }
  // 2) 兼容旧 marker（无车道几何）：退回固定矩形，但宽度收敛为单车道，
  //    不再用 7.2m 把同向两条车道一起盖住。
  if (!polys.length) {
    const vertical = marker.alias === "N2C" || marker.alias === "S2C";
    const longPx = Math.max(30, 26 * meter);
    const widePx = Math.max(10, laneWidthM * meter);
    const w = vertical ? widePx : longPx;
    const h = vertical ? longPx : widePx;
    polys.push([
      [cx - w / 2, cy - h / 2], [cx + w / 2, cy - h / 2],
      [cx + w / 2, cy + h / 2], [cx - w / 2, cy + h / 2],
    ]);
  }

  context.save();
  // 呼吸感：透明度随时间轻微起伏，提示这是"进行中的事件"
  const pulse = 0.24 + 0.08 * Math.sin(timeS * 0.35);
  context.fillStyle = `rgba(214, 112, 40, ${pulse})`;
  context.strokeStyle = "#c8641f";
  context.lineWidth = 1.6;

  for (const poly of polys) {
    const trace = () => {
      context.beginPath();
      poly.forEach((p, i) => (i ? context.lineTo(p[0], p[1]) : context.moveTo(p[0], p[1])));
      context.closePath();
    };
    trace();
    context.setLineDash([6, 4]);
    context.fill();
    context.stroke();
    context.setLineDash([]);

    // 斜向警示条纹：裁进该车道带内，不溢出到相邻车道
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const p of poly) {
      minX = Math.min(minX, p[0]); maxX = Math.max(maxX, p[0]);
      minY = Math.min(minY, p[1]); maxY = Math.max(maxY, p[1]);
    }
    context.save();
    trace();
    context.clip();
    context.strokeStyle = "rgba(255, 236, 200, 0.55)";
    context.lineWidth = 2;
    const step = 9;
    const span = maxY - minY;
    for (let d = minX - span; d < maxX + span; d += step) {
      context.beginPath();
      context.moveTo(d, minY);
      context.lineTo(d + span, maxY);
      context.stroke();
    }
    context.restore();
  }

  // 🚧 标签气泡，置于警示区上方（clamp 进画布，避免聚焦视野下被裁掉）
  const label = marker.label || "🚧 占道施工区";
  context.font = "600 11px -apple-system, 'PingFang SC', 'Microsoft YaHei', sans-serif";
  const tw = context.measureText(label).width;
  const bw = tw + 16;
  const bh = 20;
  const bx = cx - bw / 2;
  const by = Math.max(6, cy - bh - 12);
  context.shadowColor = "rgba(80, 40, 10, 0.28)";
  context.shadowBlur = 6;
  context.shadowOffsetY = 2;
  context.fillStyle = "#fff7ec";
  context.strokeStyle = "#c8641f";
  context.lineWidth = 1;
  context.beginPath();
  context.roundRect(bx, by, bw, bh, 6);
  context.fill();
  context.stroke();
  context.shadowBlur = 0;
  context.shadowOffsetY = 0;
  context.fillStyle = "#8a4413";
  context.textAlign = "center";
  context.textBaseline = "middle";
  context.fillText(label, cx, by + bh / 2 + 0.5);
  context.restore();
}

/**
 * UAV 俯视感知框（V2 示意）：按蓝图设想，在画布上画一个覆盖整片路网的
 * 蓝色虚线矩形，表示无人机俯视监控的视野范围；左上角挂标签说明是示意。
 * 纯视觉示意，不接真实设备。
 */
function drawDrone(
  context: CanvasRenderingContext2D,
  sz: { width: number; height: number },
  timeS: number,
) {
  const inset = 20;
  const x = inset;
  const y = inset + 8;
  const w = sz.width - inset * 2;
  const h = sz.height - inset * 2 - 8;

  context.save();

  // 视野范围：淡蓝半透明底 + 蓝色虚线框，随时间轻微呼吸，表示正在巡检
  const pulse = 0.5 + 0.5 * Math.sin(timeS * 0.8);
  context.fillStyle = `rgba(74, 144, 217, ${0.03 + 0.03 * pulse})`;
  context.strokeStyle = `rgba(74, 144, 217, ${0.66 + 0.22 * pulse})`;
  context.lineWidth = 1.6;
  context.setLineDash([8, 5]);
  context.beginPath();
  context.roundRect(x, y, w, h, 10);
  context.fill();
  context.stroke();
  context.setLineDash([]);

  // 标签：压在框左上角线上
  const label = "🚁 UAV 俯视感知框";
  context.font = "600 11px -apple-system, 'PingFang SC', 'Microsoft YaHei', sans-serif";
  const bw = context.measureText(label).width + 14;
  context.shadowColor = "rgba(30, 60, 90, 0.22)";
  context.shadowBlur = 5;
  context.fillStyle = "#4a90d9";
  context.beginPath();
  context.roundRect(x, y - 9, bw, 20, 5);
  context.fill();
  context.shadowBlur = 0;
  context.fillStyle = "#ffffff";
  context.textAlign = "left";
  context.textBaseline = "middle";
  context.fillText(label, x + 7, y + 1);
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
  // 车身按真实尺寸换算：SUMO 默认车长约 5m、宽约 1.8m（带最小可见尺寸保护）。
  // 之前固定 15×8px 在 430px 画布相当于 17.4m×9.3m，比车道还宽，
  // 导致两条相邻车道并排等红灯的车被画到重叠（固定配时 t=44 可见）。
  const length = Math.max(4, 5 * transform.scale);
  const width = Math.max(2, 1.8 * transform.scale);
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
 * 斜向道路（如政策分流新增的 B0↔A1 双向对角支路）方向判定。
 * 正交网格的 roadCenterLines/roadLaneDividers 只按「水平/垂直」聚类，
 * 斜车道会被误判成水平，在网格中间画出一条并不存在的横向虚线，
 * 而对角路沿线反而没有任何标线。这里单独识别斜向车道，返回单位主方向。
 */
function diagonalDirection(shape: Point[]): Point | null {
  if (shape.length < 2) return null;
  const first = shape[0];
  const last = shape[shape.length - 1];
  const dx = last[0] - first[0];
  const dy = last[1] - first[1];
  const len = Math.hypot(dx, dy);
  if (len < 20) return null;
  const ax = Math.abs(dx);
  const ay = Math.abs(dy);
  // 太接近轴向的仍交给水平/垂直逻辑；两轴位移都显著才算斜向路
  if (Math.min(ax, ay) / Math.max(ax, ay) < 0.25) return null;
  let ux = dx / len;
  let uy = dy / len;
  // 统一主方向，保证双向车道的法向截距可比
  if (ux < 0 || (ux === 0 && uy < 0)) { ux = -ux; uy = -uy; }
  return [ux, uy];
}

/** 斜向道路标线：沿道路走向的中央虚线 + 同向分道线。
 *
 * 用 (主方向 d, 法向 n) 正交基把车道点投影为「沿路坐标 t / 横向截距 c」，
 * 于是 P(t,c) = d*t + n*c。中央线取簇内 c 的中值，分道线取相邻车道中点，
 * 与正交道路「中央 1 条 + 同向分道 2 条」的口径保持一致。
 */
function diagonalRoadLines(lanes: SceneGeometry["lanes"]): {
  centers: Point[][];
  dividers: Point[][];
} {
  interface Entry { dir: Point; c: number; tMin: number; tMax: number; }
  const groups: Array<{ dir: Point; entries: Entry[] }> = [];
  for (const [id, lane] of Object.entries(lanes)) {
    if (id.startsWith(":")) continue; // 路口内部连接段不画
    const dir = diagonalDirection(lane.shape);
    if (!dir) continue;
    const n: Point = [-dir[1], dir[0]];
    let cSum = 0;
    let tMin = Infinity;
    let tMax = -Infinity;
    for (const p of lane.shape) {
      cSum += p[0] * n[0] + p[1] * n[1];
      const t = p[0] * dir[0] + p[1] * dir[1];
      tMin = Math.min(tMin, t);
      tMax = Math.max(tMax, t);
    }
    const entry: Entry = { dir, c: cSum / lane.shape.length, tMin, tMax };
    const g = groups.find(
      (x) => x.dir[0] * dir[0] + x.dir[1] * dir[1] > 0.95
    );
    if (g) g.entries.push(entry);
    else groups.push({ dir, entries: [entry] });
  }

  const centers: Point[][] = [];
  const dividers: Point[][] = [];
  for (const g of groups) {
    const d = g.dir;
    const n: Point = [-d[1], d[0]];
    const tMin = Math.min(...g.entries.map((e) => e.tMin));
    const tMax = Math.max(...g.entries.map((e) => e.tMax));
    const cs = [...new Set(g.entries.map((e) => Math.round(e.c * 100) / 100))]
      .sort((a, b) => a - b);
    if (!cs.length) continue;
    const at = (c: number): Point[] => [
      [d[0] * tMin + n[0] * c, d[1] * tMin + n[1] * c],
      [d[0] * tMax + n[0] * c, d[1] * tMax + n[1] * c],
    ];
    const center = (cs[0] + cs[cs.length - 1]) / 2;
    centers.push(at(center));
    for (let i = 1; i < cs.length; i += 1) {
      const mid = (cs[i - 1] + cs[i]) / 2;
      if (Math.abs(mid - center) > 0.2) dividers.push(at(mid));
    }
  }
  return { centers, dividers };
}

/**
 * 每条道路只画 1 条中央虚线（分隔对向车流）。
 * 单路口的一条臂含「进口 + 出口」两条 edge、每条 edge 2 车道，
 * 若按车道或按 edge 画线，一条路就会出现 2～4 条虚线。
 * 这里把外部车道按走向 + 垂直坐标聚类，一簇就是一条完整道路，
 * 取簇内车道横向坐标的平均值作为路中线：正好落在对向车流之间的空隙，
 * 车不会压线，且条数与方案讨论稿的示意一致（一条路一条虚线）。
 * 斜向道路由 diagonalRoadLines 单独处理，此处剔除，避免误画出假横虚线。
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
    if (diagonalDirection(shape)) continue; // 斜向路交给 diagonalRoadLines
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

/** 同向分道线：每条道路除中央线外，在相邻车道之间各画一条细虚线。
 *
 * 之前的地图只画 1 条中央线，每方向 2 条车道视觉上并成一条宽路——
 * 看着像「双向二车道」，相邻车道并排等红灯的两车也显得叠在一起。
 * 真实路网每方向 2 车道(195.2/198.4/201.6/204.8，间距 3.2m)，
 * 故每条路应有 3 条线：中央 1 条(分隔对向) + 同向分道 2 条。
 */
function roadLaneDividers(lanes: SceneGeometry["lanes"]): Point[][] {
  interface Entry {
    value: number;
    points: Point[];
  }
  const horizontal: Entry[] = [];
  const vertical: Entry[] = [];
  for (const [id, lane] of Object.entries(lanes)) {
    if (id.startsWith(":") || lane.shape.length < 2) continue;
    if (diagonalDirection(lane.shape)) continue; // 斜向路交给 diagonalRoadLines
    const first = lane.shape[0];
    const last = lane.shape[lane.shape.length - 1];
    const isHorizontal =
      Math.abs(last[0] - first[0]) >= Math.abs(last[1] - first[1]);
    let sum = 0;
    for (const p of lane.shape) sum += isHorizontal ? p[1] : p[0];
    (isHorizontal ? horizontal : vertical).push({
      value: sum / lane.shape.length,
      points: lane.shape,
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
      const values = [...new Set(cluster.map((e) => Math.round(e.value * 100) / 100))]
        .sort((a, b) => a - b);
      const avg = values.reduce((s, v) => s + v, 0) / values.length;
      // 相邻车道的中点即分道线位置；排除最接近中央的那条（那是中央线）
      const mids = values
        .slice(1)
        .map((v, i) => (values[i] + v) / 2)
        .filter((m) => Math.abs(m - avg) > 0.2);
      if (group.isHorizontal) {
        const xs = pts.map((p) => p[0]);
        for (const y of mids) lines.push([[Math.min(...xs), y], [Math.max(...xs), y]]);
      } else {
        const ys = pts.map((p) => p[1]);
        for (const x of mids) lines.push([[x, Math.min(...ys)], [x, Math.max(...ys)]]);
      }
      cluster = [];
    };
    for (const entry of sorted) {
      if (cluster.length && entry.value - cluster[cluster.length - 1].value > tolerance) {
        flush();
      }
      cluster.push(entry);
    }
    flush();
  }
  return lines;
}

/** 车头停在车道末端外侧的余量(米)，两种路网 FCD 实测均为 1.0 m。 */
const STOP_LINE_CAR_NOSE_M = 1.0;
/** 端点距路口中心超过此值就不算该路口的车道末端(避免误收相邻路口端点)。 */
const STOP_LINE_ENDPOINT_MAX_M = 25;

/**
 * 从真实 lane 几何推导每个内部路口、每个进口方向的停止线距离(米)。
 *
 * 取所有外部 lane 的 shape 首尾点中距该路口中心 1~25 m 的端点——它们
 * 正是路口边界上的车道末端；按四个方向分桶取中位数得 junction 半径 r，
 * 停止线 = r + 1.0 m(见 drawStopLine 的 FCD 实测说明)。
 * 跳过 ":" 开头的路口内部连接段，否则会把 junction 内缘当成车道末端。
 * 返回值按传入 junctions 的顺序、方向顺序 [东, 西, 北, 南] 对齐；
 * 某方向没有真实车道端点时返回 0，绘制端据此跳过，不再用固定距离
 * 在空地上画一条悬空停止线。
 */
function stopLineDistances(
  scene: SceneGeometry,
  junctions: Array<{ x: number; y: number }>,
): number[][] {
  const endpoints: Point[] = [];
  for (const [id, lane] of Object.entries(scene.lanes)) {
    if (id.startsWith(":") || lane.shape.length < 2) continue;
    endpoints.push(lane.shape[0], lane.shape[lane.shape.length - 1]);
  }
  return junctions.map((j) => {
    const buckets: number[][] = [[], [], [], []];
    for (const p of endpoints) {
      const ddx = p[0] - j.x;
      const ddy = p[1] - j.y;
      const axial = Math.max(Math.abs(ddx), Math.abs(ddy));
      if (axial < 1 || axial > STOP_LINE_ENDPOINT_MAX_M) continue;
      const horizontal = Math.abs(ddx) >= Math.abs(ddy);
      const dir = horizontal ? (ddx >= 0 ? 0 : 1) : (ddy >= 0 ? 2 : 3);
      buckets[dir].push(axial);
    }
    return buckets.map((vals) => {
      if (!vals.length) return 0;
      vals.sort((a, b) => a - b);
      return vals[Math.floor(vals.length / 2)] + STOP_LINE_CAR_NOSE_M;
    });
  });
}

/** 只取真实路口：排除边界桩节点，避免四周出现半截标线。 */
function innerJunctions(scene: SceneGeometry): Array<{ x: number; y: number }> {
  const b = scene.bounds;
  const junctions = scene.junctions ?? [];
  if (!junctions.length) {
    // 旧版服务不带 junctions：单路口场景，几何中心即路口，保留原兜底。
    return [
      { x: (b.min_x + b.max_x) / 2, y: (b.min_y + b.max_y) / 2 },
    ];
  }
  // 用 id 排除边界桩，而非按「距 bounds 12%」的坐标比例过滤：2x2 网格
  // 的 A0/A1/B0/B1 恰好贴近路网四角，比例过滤会把它们全部误杀，进而
  // fallback 到几何中心 (150,150)，在空地上凭空造出停止线和信号灯——
  // 这正是 policy「现状/新开支路」中间出现假灯的根因。
  const real = junctions.filter((j) => !BOUNDARY_JUNCTION_ID.test(j.id));
  return real.length ? real : junctions;
}

/**
 * 有信号控制(tlLogic)的路口：停止线与信号灯都只在这些路口出现。
 *
 * 2x2「现状/新开支路」等手工路网是 priority 让行路口，net.xml 无
 * tlLogic、回放包 traffic_light_ids 为空。让行不停车，本就不该画停止线；
 * 何况这四个角是封闭环路的路网端点。早期逻辑对每个路口固定画
 * 东/西/南/北 4 条停止线，四角共 16 条，其中一半落在没有进口道的空地上，
 * 视觉上既多余又误导（看着像有一堆受控进口）。改为与信号灯同源后，
 * 这类场景一张停止线都不画，路网骨架本身保留，结构差异更清楚。
 */
function signalizedJunctions(
  scene: SceneGeometry,
): Array<{ id: string; x: number; y: number }> {
  const tlsIds = scene.traffic_light_ids ?? [];
  if (!tlsIds.length) return [];
  const jById = new Map((scene.junctions ?? []).map((j) => [j.id, j]));
  const fallback = innerJunctions(scene)[0];
  const out: Array<{ id: string; x: number; y: number }> = [];
  for (const id of tlsIds.slice(0, 16)) {
    const j = jById.get(id) ?? (tlsIds.length === 1 ? fallback : undefined);
    if (j) out.push({ id, x: j.x, y: j.y });
  }
  return out;
}

export default function TrafficCanvas({
  scene,
  state,
  selectedVehicleId,
  onSelectVehicle,
  focusRadius,
  frames,
  playbackRef,
  workzone,
  droneOn,
}: Props) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [size, setSize] = useState({ width: 800, height: 520 });
  const frameRef = useRef<{ transform: Transform | null }>({ transform: null });
  // 静态路网层：路缘/沥青/标线/停止线不随帧变化，画一次后每帧 drawImage，
  // raf 循环只重画信号灯与车辆，60fps 下开销极小。
  const staticLayerRef = useRef<HTMLCanvasElement | null>(null);
  const staticKeyRef = useRef("");
  // 用 ref 镜像高频变化的 props/size：raf 循环每帧读最新值，
  // 但无需因 state 更新而重建循环本身。
  const propsRef = useRef({ state, selectedVehicleId, frames, playbackRef, workzone, droneOn, scene });
  propsRef.current = { state, selectedVehicleId, frames, playbackRef, workzone, droneOn, scene };
  const sizeRef = useRef(size);
  sizeRef.current = size;
  const focusRef = useRef(focusRadius);
  focusRef.current = focusRadius;

  // 视口状态放在 ref 里：rAF 每帧直接读，缩放时不会重建渲染循环。
  const viewRef = useRef<Viewport>({ ...DEFAULT_VIEW });
  const [zoomPct, setZoomPct] = useState(100);
  const suppressClickRef = useRef(false);

  const setView = (next: Viewport, label = true) => {
    viewRef.current = next;
    if (label) setZoomPct(Math.round(next.zoom * 100));
  };
  /** 广播给宿主页面，由它转发到另一张地图，保证双图并排时视野一致。 */
  const broadcastView = () => {
    if (window.parent && window.parent !== window) {
      const v = viewRef.current;
      window.parent.postMessage(
        { source: "skybound-host", action: "viewport",
          zoom: v.zoom, panX: v.panX, panY: v.panY }, "*");
    }
  };
  const zoomBy = (factor: number) => {
    const v = viewRef.current;
    setView({ ...v, zoom: clampZoom(v.zoom * factor) });
    broadcastView();
  };
  const resetView = () => {
    setView({ ...DEFAULT_VIEW });
    broadcastView();
  };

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

  // 滚轮缩放 / 中键(或左键)拖拽平移 / 双击复位。
  // 必须用原生监听：wheel 需要 passive:false 才能 preventDefault 阻止父页面滚动。
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;

    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      const rect = canvas.getBoundingClientRect();
      const mx = e.clientX - rect.left;
      const my = e.clientY - rect.top;
      const cx = rect.width / 2;
      const cy = rect.height / 2;
      const v = viewRef.current;
      const z1 = clampZoom(v.zoom * Math.exp(-e.deltaY * 0.0015));
      const k = z1 / v.zoom;
      // 以鼠标所在点为锚：缩放后该屏幕点仍对应同一路网坐标
      setView({
        zoom: z1,
        panX: (mx - cx) - (mx - cx - v.panX) * k,
        panY: (my - cy) - (my - cy - v.panY) * k,
      });
      broadcastView();
    };

    let drag: { x: number; y: number; panX: number; panY: number; moved: boolean } | null = null;
    const onDown = (e: PointerEvent) => {
      if (e.button !== 1 && e.button !== 0) return;
      drag = { x: e.clientX, y: e.clientY,
               panX: viewRef.current.panX, panY: viewRef.current.panY, moved: false };
      if (e.button === 1) e.preventDefault();  // 阻止中键自动滚动
    };
    const onMove = (e: PointerEvent) => {
      if (!drag) return;
      const dx = e.clientX - drag.x;
      const dy = e.clientY - drag.y;
      if (!drag.moved && Math.hypot(dx, dy) < 4) return;  // 与点选车辆区分
      drag.moved = true;
      canvas.style.cursor = "grabbing";
      setView({ ...viewRef.current, panX: drag.panX + dx, panY: drag.panY + dy }, false);
    };
    const onUp = () => {
      if (drag?.moved) {
        suppressClickRef.current = true;  // 拖拽结束的 click 不当作选车
        window.setTimeout(() => { suppressClickRef.current = false; }, 0);
        broadcastView();
      }
      drag = null;
      canvas.style.cursor = "crosshair";
    };
    const onDblClick = (e: MouseEvent) => {
      e.preventDefault();
      setView({ ...DEFAULT_VIEW });
      broadcastView();
    };

    canvas.addEventListener("wheel", onWheel, { passive: false });
    canvas.addEventListener("pointerdown", onDown);
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    canvas.addEventListener("dblclick", onDblClick);
    return () => {
      canvas.removeEventListener("wheel", onWheel);
      canvas.removeEventListener("pointerdown", onDown);
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      canvas.removeEventListener("dblclick", onDblClick);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 宿主转发的另一张地图视口：只应用、不再广播，避免消息回环。
  useEffect(() => {
    const onMsg = (e: MessageEvent) => {
      const d = e.data;
      if (!d || d.source !== "skybound-host" || d.action !== "applyViewport") return;
      setView({
        zoom: clampZoom(Number(d.zoom) || 1),
        panX: Number(d.panX) || 0,
        panY: Number(d.panY) || 0,
      });
    };
    window.addEventListener("message", onMsg);
    return () => window.removeEventListener("message", onMsg);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!scene) return;
    let raf = 0;
    let builtScene: SceneGeometry | null = null;

    /** 静态路网层：只依赖场景与画布尺寸，重建时机由 render 循环决定。 */
    const buildStatic = (sz: { width: number; height: number }, radius?: number) => {
      const dpr = window.devicePixelRatio || 1;
      const layer = document.createElement("canvas");
      layer.width = sz.width * dpr;
      layer.height = sz.height * dpr;
      const ctx = layer.getContext("2d");
      if (!ctx) return;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.lineCap = "round";
      ctx.lineJoin = "round";

      ctx.fillStyle = COLORS.ground;
      ctx.fillRect(0, 0, sz.width, sz.height);
      drawBlocks(ctx, sz.width, sz.height);

      const transform = createTransform(scene, sz.width, sz.height, radius, viewRef.current);
      frameRef.current.transform = transform;
      const lanePx = lanePixelWidth(transform.scale);

      // 1) 路缘：所有车道外扩一圈，相邻车道合并成连续路面
      ctx.strokeStyle = COLORS.curb;
      ctx.lineWidth = lanePx + 5;
      for (const [, lane] of Object.entries(scene.lanes)) {
        tracePath(ctx, lane.shape, transform);
        ctx.stroke();
      }
      // 2) 沥青
      ctx.strokeStyle = COLORS.asphalt;
      ctx.lineWidth = lanePx;
      for (const [, lane] of Object.entries(scene.lanes)) {
        tracePath(ctx, lane.shape, transform);
        ctx.stroke();
      }
      // 3) 道路中央虚线：每条道路一条，分隔对向车流；
      //    斜向对角支路沿其走向单独补线（正交聚类画不出斜线）
      const diag = diagonalRoadLines(scene.lanes);
      ctx.strokeStyle = COLORS.laneMark;
      ctx.lineWidth = 1.2;
      ctx.setLineDash([10, 10]);
      for (const line of [...roadCenterLines(scene.lanes), ...diag.centers]) {
        tracePath(ctx, line, transform);
        ctx.stroke();
      }
      // 3b) 同向分道线：比中央线更细更淡，把每方向的两条车道分开。
      // 没有它时双向四车道看着像双向二车道，并排车也显得叠在一起。
      ctx.strokeStyle = "rgba(227, 236, 225, 0.55)";
      ctx.lineWidth = 0.8;
      ctx.setLineDash([6, 8]);
      for (const line of [...roadLaneDividers(scene.lanes), ...diag.dividers]) {
        tracePath(ctx, line, transform);
        ctx.stroke();
      }
      ctx.setLineDash([]);

      // 4) 路口停止线（纯机动车场景，不画人行横道）
      // 距离从真实 lane 几何按路口/方向动态推导，不能写死 11.4 m。
      // 只在有信号控制的路口画：priority 让行路口不设停车线，2x2 政策场景
      // traffic_light_ids 为空 -> 一张停止线都不画（早期四角共 16 条）。
      // 该方向没有真实进口车道端点时 stopLineDistances 返回 0，一并跳过。
      const signed = signalizedJunctions(scene);
      const stops = stopLineDistances(scene, signed);
      const dirs = [
        [1, 0],
        [-1, 0],
        [0, 1],
        [0, -1],
      ] as const;
      signed.forEach((j, ji) => {
        const cx = transform.x(j.x);
        const cy = transform.y(j.y);
        dirs.forEach(([dx, dy], di) => {
          const stopM = stops[ji][di];
          if (stopM > 0) {
            drawStopLine(ctx, cx, cy, dx, dy, transform.scale, lanePx, stopM);
          }
        });
      });
      staticLayerRef.current = layer;
    };

    const render = () => {
      const canvas = canvasRef.current;
      const context = canvas?.getContext("2d");
      if (canvas && context) {
        const sz = sizeRef.current;
        const dpr = window.devicePixelRatio || 1;
        // 场景、尺寸或视口(缩放/平移)变化时重建静态层；平时每帧只画动态层。
        const view = viewRef.current;
        const key = `${sz.width}x${sz.height}@${view.zoom.toFixed(3)}@${view.panX.toFixed(1)}@${view.panY.toFixed(1)}`;
        if (builtScene !== scene || staticKeyRef.current !== key) {
          canvas.width = sz.width * dpr;
          canvas.height = sz.height * dpr;
          canvas.style.width = `${sz.width}px`;
          canvas.style.height = `${sz.height}px`;
          buildStatic(sz, focusRef.current);
          staticKeyRef.current = key;
          builtScene = scene;
        }
        context.setTransform(dpr, 0, 0, dpr, 0, 0);
        context.clearRect(0, 0, sz.width, sz.height);
        const layer = staticLayerRef.current;
        if (layer) context.drawImage(layer, 0, 0, sz.width, sz.height);

        const transform = frameRef.current.transform;
        const { state: st, selectedVehicleId: sel, frames: fr, playbackRef: pb, workzone: wz, droneOn: drone, scene: sc } = propsRef.current;
        if (transform) {
          // 播放时钟只在画布的 rAF 里推进：一帧一次，60FPS，零 HTTP 轮询。
          // UI 的进度条/倍速按钮只改这个 controller 的字段，不参与渲染循环。
          const ctrl = pb?.current;
          let viewState: SimulationState = st;
          if (ctrl?.data) {
            if (ctrl.playing) {
              const now = performance.now();
              const dt = Math.min(Math.max((now - ctrl.lastRealAt) / 1000, 0), 0.25);
              ctrl.lastRealAt = now;
              ctrl.time += dt * ctrl.speed;
              if (ctrl.time >= ctrl.data.duration_s) {
                ctrl.time = ctrl.data.duration_s;
                ctrl.playing = false;
              }
            }
            viewState = sampleBundle(ctrl.data, ctrl.time);
          } else {
            // 旧的关键帧路径保留：工作台未加载到回放包时仍能显示实时服务状态。
            const buf = fr ? fr.current : null;
            if (buf && buf.prev && buf.curr && buf.curr.time_s > buf.prev.time_s) {
              const span = buf.curr.time_s - buf.prev.time_s;
              const simTime =
                buf.prev.time_s + ((performance.now() - buf.prevAt) / 1000) * buf.rate;
              let alpha = (simTime - buf.prev.time_s) / span;
              if (alpha > 1) alpha = 1;
              if (alpha < 0) alpha = 0;
              viewState = {
                ...buf.curr,
                time_s: simTime,
                vehicles: interpolateVehicles(buf.prev, buf.curr, alpha),
              };
            }
          }

          // 5) 信号灯：只画场景里真实声明的 tlLogic（traffic_light_ids 与
          //    junction id 一一对应），颜色取当前帧该灯自己的相位状态。
          //    2x2「现状/新开支路」等 priority 让行路口没有 tlLogic，
          //    traffic_light_ids 为空：此时不应画任何灯。旧逻辑用
          //    innerJunctions 的几何中心兜底画了个恒灰"假灯"，既不随
          //    相位变化也不控车，看起来正是「中间没修路却有灯、灯不起作用」。
          // 与停止线同源：只画场景里真实声明的 tlLogic，无信号场景不画灯。
          const signedLights = signalizedJunctions(scene);
          if (signedLights.length) {
            const stateById = new Map(
              (viewState.traffic_lights ?? []).map((t) => [t.id, t.state ?? ""]),
            );
            for (const j of signedLights) {
              const st = stateById.get(j.id) ?? viewState.traffic_lights?.[0]?.state ?? "";
              drawSignal(context, transform.x(j.x), transform.y(j.y), signalColor(st));
            }
          }

          // 6) 车辆：相邻两秒之间按 vehicle_id 线性插值后的结果
          for (const vehicle of viewState.vehicles) {
            drawVehicle(context, vehicle, transform, vehicle.id === sel);
          }

          // 7) 占道施工标注：只在新仿真下发后出现，且只在事件时间窗内显示。
          //    播放头取 controller.time（rAF 里刚推进过），与画面严格同步。
          if (wz) {
            const ctrl = pb?.current;
            const clock = ctrl?.data ? ctrl.time : viewState.time_s;
            drawWorkzone(context, wz, transform, clock, sc);
          }

          // 8) UAV 俯视感知框（V2 示意）：开关打开时覆盖整片路网，随播放头呼吸。
          if (drone) {
            const ctrl = pb?.current;
            const clock = ctrl?.data ? ctrl.time : viewState.time_s;
            drawDrone(context, sz, clock);
          }
        }
      }
      raf = requestAnimationFrame(render);
    };
    raf = requestAnimationFrame(render);
    return () => cancelAnimationFrame(raf);
  }, [scene]);

  function handleClick(event: ReactMouseEvent<HTMLCanvasElement>) {
    if (suppressClickRef.current) {  // 刚拖拽完，不误选车辆
      suppressClickRef.current = false;
      return;
    }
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

  const hudBtn: CSSProperties = {
    border: "1px solid rgba(61,90,82,0.28)", background: "#fff", color: "#3d5a52",
    borderRadius: 5, width: 22, height: 20, lineHeight: "18px", padding: 0,
    cursor: "pointer", fontSize: 12, textAlign: "center",
  };
  return (
    <div style={{ position: "relative", width: "100%", height: "100%" }}>
      <canvas
        ref={canvasRef}
        className="traffic-canvas"
        onClick={handleClick}
        aria-label="SUMO 车辆与信号实时地图（滚轮缩放、中键或左键拖动平移、双击复位）"
      />
      <div
        style={{
          position: "absolute", right: 10, bottom: 10, zIndex: 2,
          display: "flex", alignItems: "center", gap: 4,
          padding: "4px 7px", borderRadius: 8,
          background: "rgba(255,255,255,0.88)",
          border: "1px solid rgba(61,90,82,0.22)",
          boxShadow: "0 2px 8px rgba(0,0,0,0.08)",
          fontSize: 11, color: "#3d5a52", userSelect: "none",
        }}
      >
        <button style={hudBtn} onClick={() => zoomBy(1.25)} title="放大">＋</button>
        <span style={{ minWidth: 38, textAlign: "center", fontVariantNumeric: "tabular-nums" }}>
          {zoomPct}%
        </span>
        <button style={hudBtn} onClick={() => zoomBy(0.8)} title="缩小">－</button>
        <button style={{ ...hudBtn, width: "auto", padding: "0 6px" }}
                onClick={resetView} title="恢复默认视野">复位</button>
        <span style={{ opacity: 0.68, marginLeft: 3 }}>
          滚轮缩放 · 拖动平移 · 双击复位
        </span>
      </div>
    </div>
  );
}
