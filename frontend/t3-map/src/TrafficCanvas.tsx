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
}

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
  };
}

function vehicleColor(speed: number): string {
  const ratio = Math.max(0, Math.min(1, speed / 14));
  const hue = 8 + ratio * 145;
  return `hsl(${hue} 82% 58%)`;
}

function drawLane(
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
  context.lineCap = "round";
  context.lineJoin = "round";
  context.strokeStyle = "#1a263a";
  context.lineWidth = 10;
  context.stroke();
  context.strokeStyle = "#34445f";
  context.lineWidth = 1.2;
  context.stroke();
}

function drawVehicle(
  context: CanvasRenderingContext2D,
  vehicle: Vehicle,
  transform: Transform,
  selected: boolean,
) {
  const x = transform.x(vehicle.x);
  const y = transform.y(vehicle.y);
  context.save();
  context.translate(x, y);
  context.rotate((-vehicle.angle_deg * Math.PI) / 180);
  context.shadowColor = selected ? "#fff7b2" : vehicleColor(vehicle.speed_ms);
  context.shadowBlur = selected ? 18 : 7;
  context.fillStyle = selected ? "#fff7b2" : vehicleColor(vehicle.speed_ms);
  context.beginPath();
  context.roundRect(-5, -3, 10, 6, 2);
  context.fill();
  if (selected) {
    context.strokeStyle = "#ffffff";
    context.lineWidth = 1.5;
    context.stroke();
  }
  context.restore();
}

function signalGroupColor(value: string): string {
  if (value === "G") return "#40e884";
  if (value === "g") return "#26a965";
  if (value === "y" || value === "Y") return "#f5c84b";
  if (value === "r" || value === "R") return "#ff5f6d";
  return "#738096";
}

function signalGroups(state: string): Array<{ value: string; count: number }> {
  if (!state) return [];
  const groups: Array<{ value: string; count: number }> = [];
  for (const value of state) {
    const previous = groups.at(-1);
    if (previous?.value === value) previous.count += 1;
    else groups.push({ value, count: 1 });
  }
  return groups;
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

    const background = context.createLinearGradient(0, 0, size.width, size.height);
    background.addColorStop(0, "#07101f");
    background.addColorStop(1, "#0a1728");
    context.fillStyle = background;
    context.fillRect(0, 0, size.width, size.height);

    context.strokeStyle = "rgba(91, 126, 168, 0.07)";
    context.lineWidth = 1;
    for (let x = 0; x < size.width; x += 36) {
      context.beginPath();
      context.moveTo(x, 0);
      context.lineTo(x, size.height);
      context.stroke();
    }
    for (let y = 0; y < size.height; y += 36) {
      context.beginPath();
      context.moveTo(0, y);
      context.lineTo(size.width, y);
      context.stroke();
    }

    const transform = createTransform(scene, size.width, size.height);
    frameRef.current.transform = transform;
    for (const lane of Object.values(scene.lanes)) {
      drawLane(context, lane.shape, transform);
    }

    const centerX = transform.x((scene.bounds.min_x + scene.bounds.max_x) / 2);
    const centerY = transform.y((scene.bounds.min_y + scene.bounds.max_y) / 2);
    const signal = state.traffic_lights[0];
    if (signal) {
      const groups = signalGroups(signal.state);
      const spacing = 14;
      const rowWidth = Math.max(0, (groups.length - 1) * spacing);
      groups.forEach((group, index) => {
        context.beginPath();
        context.arc(
          centerX - rowWidth / 2 + index * spacing,
          centerY,
          4.2,
          0,
          Math.PI * 2,
        );
        context.fillStyle = signalGroupColor(group.value);
        context.shadowColor = signalGroupColor(group.value);
        context.shadowBlur = 9;
        context.fill();
      });
      context.shadowBlur = 0;
    }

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
    let nearestDistance = 14;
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
