from __future__ import annotations

import os
import sys
import shutil
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


def _ensure_traci_import():
    try:
        import traci  # type: ignore

        return traci
    except ImportError:
        sumo_home = os.environ.get("SUMO_HOME")
        if sumo_home:
            tools_dir = os.path.join(sumo_home, "tools")
            if tools_dir not in sys.path:
                sys.path.append(tools_dir)
            import traci  # type: ignore

            return traci
        raise


def _select_sumo_binary(gui: bool = False) -> str:
    if gui and shutil.which("sumo-gui"):
        return "sumo-gui"
    return "sumo"


def _net_from_cfg(cfg_path: str) -> str:
    cfg_abs = os.path.abspath(cfg_path)
    root = ET.parse(cfg_abs).getroot()
    net_el = root.find(".//net-file")
    if net_el is None:
        raise ValueError(f"net-file not found in cfg: {cfg_abs}")
    net_val = (net_el.get("value") or "").strip()
    if not net_val:
        raise ValueError(f"net-file value missing in cfg: {cfg_abs}")
    return os.path.abspath(os.path.join(os.path.dirname(cfg_abs), net_val))


def _tripinfo_from_cfg(cfg_path: str) -> Optional[str]:
    root = ET.parse(os.path.abspath(cfg_path)).getroot()
    tripinfo_el = root.find(".//tripinfo-output")
    if tripinfo_el is None:
        return None
    value = (tripinfo_el.get("value") or "").strip()
    if not value:
        return None
    return os.path.abspath(os.path.join(os.path.dirname(cfg_path), value))


def _edge_ids_by_name(net_path: str, road_name: str) -> List[str]:
    root = ET.parse(net_path).getroot()
    matches: List[str] = []
    for edge in root.findall("edge"):
        edge_id = edge.get("id")
        name = edge.get("name")
        if not edge_id or edge_id.startswith(":"):
            continue
        if name == road_name:
            matches.append(edge_id)
    return matches


def _edge_name_by_id(net_path: str, edge_id: str) -> Optional[str]:
    root = ET.parse(net_path).getroot()
    for edge in root.findall("edge"):
        if edge.get("id") == edge_id:
            return edge.get("name")
    return None


@dataclass
class LeadingVehicleSlowdownEvent:
    road_name: str
    edge_id: str
    trigger_time_s: float
    duration_s: float
    target_speed_mps: float
    trigger_window_s: float = 30.0
    edge_ids: List[str] = field(default_factory=list)
    event_type: str = "leading_vehicle_slowdown"

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "LeadingVehicleSlowdownEvent":
        return cls(
            road_name=str(payload["road_name"]),
            edge_id=str(payload.get("edge_id") or ""),
            trigger_time_s=float(payload["trigger_time_s"]),
            duration_s=float(payload["duration_s"]),
            target_speed_mps=float(payload.get("target_speed_mps", 0.2)),
            trigger_window_s=float(payload.get("trigger_window_s", 30.0)),
        )


class TraCIProcessController:
    def __init__(self, cfg_path: str, gui: bool = False) -> None:
        self.cfg_path = os.path.abspath(cfg_path)
        self.gui = gui
        self.traci = _ensure_traci_import()
        self.net_path = _net_from_cfg(self.cfg_path)

    def run(self, step_limit: int, event_specs: List[Dict[str, Any]] | None = None) -> Dict[str, Any]:
        events = [LeadingVehicleSlowdownEvent.from_dict(spec) for spec in (event_specs or [])]
        for event in events:
            if event.edge_id:
                event.edge_ids = [event.edge_id]
                if not event.road_name or event.road_name == event.edge_id:
                    event.road_name = _edge_name_by_id(self.net_path, event.edge_id) or event.edge_id
            else:
                event.edge_ids = _edge_ids_by_name(self.net_path, event.road_name)

        # binary = _select_sumo_binary(gui=self.gui)
        binary = "sumo-gui"
        self.traci.start([binary, "-c", self.cfg_path, "--quit-on-end"])
        try:
            event_results = self._simulate(step_limit=step_limit, events=events)
        finally:
            self.traci.close()

        return {
            "artifacts": {
                "cfg": self.cfg_path,
                "tripinfo": _tripinfo_from_cfg(self.cfg_path),
                "net": self.net_path,
            },
            "used_traci": True,
            "event_results": event_results,
        }

    def _simulate(self, step_limit: int, events: List[LeadingVehicleSlowdownEvent]) -> List[Dict[str, Any]]:
        results = [self._new_event_result(event) for event in events]

        for _ in range(int(step_limit)):
            self.traci.simulationStep()
            sim_time = float(self.traci.simulation.getTime())

            for idx, event in enumerate(events):
                result = results[idx]
                if not result["found_matching_edges"]:
                    continue

                if not result["triggered"]:
                    if sim_time < event.trigger_time_s:
                        continue
                    if sim_time > event.trigger_time_s + event.trigger_window_s:
                        result["status"] = "missed"
                        result["message"] = (
                            f"No vehicle found on {event.road_name} between "
                            f"{event.trigger_time_s:.1f}s and "
                            f"{event.trigger_time_s + event.trigger_window_s:.1f}s"
                        )
                        continue
                    self._maybe_trigger_event(event, result, sim_time)

                if result["triggered"] and not result["released"]:
                    self._update_queue_metrics(result)
                    if sim_time >= result["release_time_s"]:
                        self._capture_release_snapshot(result)
                        self.traci.vehicle.setSpeed(result["vehicle_id"], -1)
                        result["released"] = True
                        result["status"] = "completed"
                        result["queue_formed"] = result["max_queue_length"] >= 2
                        if result.get("control_params"):
                            result["control_params"]["released"] = True

            if self.traci.simulation.getMinExpectedNumber() <= 0:
                break

        for result in results:
            if result["triggered"] and not result["released"]:
                self._capture_release_snapshot(result)
                self.traci.vehicle.setSpeed(result["vehicle_id"], -1)
                result["released"] = True
                result["status"] = "completed"
                result["queue_formed"] = result["max_queue_length"] >= 2
                if result.get("control_params"):
                    result["control_params"]["released"] = True

        return results

    def _maybe_trigger_event(
        self,
        event: LeadingVehicleSlowdownEvent,
        result: Dict[str, Any],
        sim_time: float,
    ) -> None:
        vehicle_rows: List[Dict[str, Any]] = []
        for edge_id in event.edge_ids:
            for vehicle_id in self.traci.edge.getLastStepVehicleIDs(edge_id):
                vehicle_rows.append(
                    {
                        "vehicle_id": vehicle_id,
                        "edge_id": edge_id,
                        "lane_id": self.traci.vehicle.getLaneID(vehicle_id),
                        "lane_position": float(self.traci.vehicle.getLanePosition(vehicle_id)),
                        "speed_mps": float(self.traci.vehicle.getSpeed(vehicle_id)),
                        "route_id": str(self.traci.vehicle.getRouteID(vehicle_id) or ""),
                    }
                )

        if not vehicle_rows:
            return

        leader = max(vehicle_rows, key=lambda row: row["lane_position"])
        controlled_vehicle = {
            "vehicle_id": leader["vehicle_id"],
            "edge_id": leader["edge_id"],
            "lane_id": leader["lane_id"],
            "route_id": leader["route_id"],
            "speed_before_control_mps": leader["speed_mps"],
            "position_before_control_m": leader["lane_position"],
        }
        self.traci.vehicle.setSpeed(leader["vehicle_id"], float(event.target_speed_mps))

        result["triggered"] = True
        result["vehicle_id"] = leader["vehicle_id"]
        result["edge_id"] = leader["edge_id"]
        result["lane_id"] = leader["lane_id"]
        result["trigger_time_actual_s"] = sim_time
        result["release_time_s"] = sim_time + float(event.duration_s)
        result["leader_position_at_trigger_m"] = leader["lane_position"]
        result["controlled_vehicle"] = controlled_vehicle
        result["candidate_vehicles_at_trigger"] = sorted(
            vehicle_rows,
            key=lambda row: row["lane_position"],
            reverse=True,
        )
        result["control_params"] = {
            "event_type": event.event_type,
            "road_name": event.road_name,
            "matching_edge_ids": list(event.edge_ids),
            "configured_trigger_time_s": float(event.trigger_time_s),
            "actual_trigger_time_s": float(sim_time),
            "configured_duration_s": float(event.duration_s),
            "target_speed_mps": float(event.target_speed_mps),
            "release_time_s": float(sim_time + float(event.duration_s)),
            "selected_vehicle_id": leader["vehicle_id"],
            "selected_edge_id": leader["edge_id"],
            "selected_lane_id": leader["lane_id"],
            "selected_route_id": leader["route_id"],
            "selected_vehicle_speed_before_control_mps": leader["speed_mps"],
            "selected_vehicle_position_before_control_m": leader["lane_position"],
            "released": False,
        }
        result["status"] = "running"
        result["message"] = (
            f"Triggered slowdown for vehicle {leader['vehicle_id']} "
            f"on {event.road_name} at {sim_time:.1f}s"
        )

    def _update_queue_metrics(self, result: Dict[str, Any]) -> None:
        vehicle_id = result.get("vehicle_id")
        lane_id = result.get("lane_id")
        if not vehicle_id or not lane_id:
            return
        try:
            leader_position = float(self.traci.vehicle.getLanePosition(vehicle_id))
            lane_vehicle_ids = list(self.traci.lane.getLastStepVehicleIDs(lane_id))
        except Exception:
            return

        followers = 0
        slow_followers = 0
        for follower_id in lane_vehicle_ids:
            if follower_id == vehicle_id:
                continue
            try:
                follower_position = float(self.traci.vehicle.getLanePosition(follower_id))
                follower_speed = float(self.traci.vehicle.getSpeed(follower_id))
            except Exception:
                continue
            if follower_position < leader_position:
                followers += 1
                if follower_speed < 2.0:
                    slow_followers += 1

        result["max_queue_length"] = max(int(result["max_queue_length"]), followers)
        result["max_slow_followers"] = max(int(result["max_slow_followers"]), slow_followers)

    def _capture_release_snapshot(self, result: Dict[str, Any]) -> None:
        vehicle_id = result.get("vehicle_id")
        if not vehicle_id:
            return
        try:
            speed_now = float(self.traci.vehicle.getSpeed(vehicle_id))
            position_now = float(self.traci.vehicle.getLanePosition(vehicle_id))
        except Exception:
            return

        controlled_vehicle = result.get("controlled_vehicle") or {}
        controlled_vehicle["speed_before_release_mps"] = speed_now
        controlled_vehicle["position_before_release_m"] = position_now
        result["controlled_vehicle"] = controlled_vehicle

        control_params = result.get("control_params") or {}
        control_params["selected_vehicle_speed_before_release_mps"] = speed_now
        control_params["selected_vehicle_position_before_release_m"] = position_now
        result["control_params"] = control_params

    @staticmethod
    def _new_event_result(event: LeadingVehicleSlowdownEvent) -> Dict[str, Any]:
        found_matching_edges = bool(event.edge_ids)
        return {
            "event_type": event.event_type,
            "road_name": event.road_name,
            "configured_trigger_time_s": event.trigger_time_s,
            "configured_duration_s": event.duration_s,
            "target_speed_mps": event.target_speed_mps,
            "matching_edge_ids": event.edge_ids,
            "found_matching_edges": found_matching_edges,
            "triggered": False,
            "released": False,
            "vehicle_id": None,
            "edge_id": None,
            "lane_id": None,
            "leader_position_at_trigger_m": None,
            "trigger_time_actual_s": None,
            "release_time_s": None,
            "max_queue_length": 0,
            "max_slow_followers": 0,
            "queue_formed": False,
            "controlled_vehicle": None,
            "candidate_vehicles_at_trigger": [],
            "control_params": {
                "event_type": event.event_type,
                "road_name": event.road_name,
                "matching_edge_ids": list(event.edge_ids),
                "configured_trigger_time_s": float(event.trigger_time_s),
                "configured_duration_s": float(event.duration_s),
                "target_speed_mps": float(event.target_speed_mps),
                "selected_vehicle_id": None,
                "selected_edge_id": None,
                "selected_lane_id": None,
                "selected_route_id": None,
                "released": False,
            },
            "status": "pending" if found_matching_edges else "error",
            "message": (
                ""
                if found_matching_edges
                else f"No matching edge name found in the network for '{event.road_name}'"
            ),
        }
