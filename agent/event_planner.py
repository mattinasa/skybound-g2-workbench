from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, Optional


@dataclass
class TrafficEventIntent:
    op: str
    road_name: str
    edge_id: str
    trigger_time_s: float
    duration_s: float
    target_speed_mps: float

    def to_modify_params(self) -> Dict[str, Any]:
        return {
            "op": self.op,
            "road_name": self.road_name,
            "edge_id": self.edge_id,
            "trigger_time_s": self.trigger_time_s,
            "duration_s": self.duration_s,
            "target_speed_mps": self.target_speed_mps,
        }


class TrafficEventPlannerAgent:
    """
    Specialized planner for runtime traffic-event requests.

    It is intentionally deterministic and narrow:
    - recognize an event request from natural language
    - produce MODIFY -> RUN -> ANALYZE -> STOP
    - avoid depending on an external LLM for the event demo path
    """

    def can_handle(self, goal: str) -> bool:
        return self.parse_intent(goal) is not None

    def parse_intent(self, goal: str) -> Optional[TrafficEventIntent]:
        text = (goal or "").strip()
        if not text:
            return None

        lowered = text.lower()
        if "leading vehicle" not in lowered:
            return None
        if "slow down" not in lowered and "slowdown" not in lowered and "stop" not in lowered:
            return None

        time_match = re.search(r"at\s+(\d+(?:\.\d+)?)\s+seconds?", text, flags=re.I)
        duration_match = re.search(r"for\s+(\d+(?:\.\d+)?)\s+seconds?", text, flags=re.I)

        if not time_match or not duration_match:
            return None

        target_speed_mps = self._extract_target_speed(lowered)
        selected_edge = None
        context = getattr(self, "_current_context", None) or {}
        if isinstance(context, dict):
            selected_edge = context.get("selected_edge")
        if not isinstance(selected_edge, dict) or not selected_edge.get("edge_id"):
            return None

        edge_id = str(selected_edge.get("edge_id"))
        road_name = str(selected_edge.get("edge_name") or edge_id)

        return TrafficEventIntent(
            op="inject_leading_vehicle_slowdown",
            road_name=road_name,
            edge_id=edge_id,
            trigger_time_s=float(time_match.group(1)),
            duration_s=float(duration_match.group(1)),
            target_speed_mps=target_speed_mps,
        )

    def decide_next_action(self, state) -> Optional[Dict[str, Any]]:
        self._current_context = getattr(state, "context", {}) or {}
        intent = self.parse_intent(state.goal)
        if intent is None:
            if self._looks_like_event_request(state.goal):
                selected_edge = (getattr(state, "context", {}) or {}).get("selected_edge")
                if not selected_edge:
                    return {
                        "action": "STOP",
                        "params": {},
                        "reason": "select a road on the interactive map before injecting an event",
                        "decision": {"summary": "Select a road on the map first"},
                    }
            return None

        artifacts = state.artifacts
        if not artifacts.net:
            return {
                "action": "STOP",
                "params": {},
                "reason": "traffic event planning requires an existing network",
                "decision": {"summary": "Need an existing network before injecting an event"},
            }

        if not artifacts.routes or not artifacts.cfg:
            return {
                "action": "STOP",
                "params": {},
                "reason": "traffic event planning requires routes and cfg",
                "decision": {"summary": "Need routes and SUMO config before injecting an event"},
            }

        last_action = state.history[-1].action if state.history else None
        last_params = state.history[-1].params if state.history else {}
        intent_params = intent.to_modify_params()

        if last_action is None:
            return {
                "action": "MODIFY",
                "params": intent_params,
                "reason": "schedule runtime slowdown event",
                "decision": {"summary": "Schedule a TraCI vehicle slowdown event"},
            }

        if last_action == "MODIFY":
            if last_params != intent_params:
                return {
                    "action": "MODIFY",
                    "params": intent_params,
                    "reason": "refresh runtime slowdown event parameters",
                    "decision": {"summary": "Refresh the TraCI vehicle slowdown event"},
                }
            return {
                "action": "RUN",
                "params": {
                    "gui": False,
                    "steps": self.suggest_step_limit(intent),
                },
                "reason": "run the simulation with the scheduled event",
                "decision": {"summary": "Run simulation with traffic event"},
            }

        if last_action == "RUN":
            return {
                "action": "ANALYZE",
                "params": {"metric": "all"},
                "reason": "analyze event impact after the run",
                "decision": {"summary": "Analyze queue and KPI impact"},
            }

        if last_action == "ANALYZE":
            return {
                "action": "STOP",
                "params": {},
                "reason": "traffic event demo completed",
                "decision": {"summary": "Traffic event demo complete"},
            }

        return {
            "action": "MODIFY",
            "params": intent_params,
            "reason": "resume event workflow from the traffic event plan",
            "decision": {"summary": "Resume traffic event execution"},
        }

    @staticmethod
    def suggest_step_limit(intent: TrafficEventIntent) -> int:
        return int(max(600, intent.trigger_time_s + intent.duration_s + 180))

    @staticmethod
    def _looks_like_event_request(text: str) -> bool:
        lowered = (text or "").lower()
        return "leading vehicle" in lowered and (
            "slow down" in lowered or "slowdown" in lowered or "stop" in lowered
        )

    @staticmethod
    def _extract_target_speed(lowered_text: str) -> float:
        if "almost complete stop" in lowered_text or "almost-complete stop" in lowered_text:
            return 0.2
        if "complete stop" in lowered_text:
            return 0.0

        mph_match = re.search(r"to\s+(\d+(?:\.\d+)?)\s*mph", lowered_text)
        if mph_match:
            return round(float(mph_match.group(1)) * 0.44704, 3)

        mps_match = re.search(r"to\s+(\d+(?:\.\d+)?)\s*m/s", lowered_text)
        if mps_match:
            return round(float(mps_match.group(1)), 3)

        return 0.2
