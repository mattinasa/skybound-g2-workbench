import os, json, time
# from pydantic import BaseModel, Field
from typing import Optional, Dict, Any, List
from dataclasses import dataclass, field, asdict

@dataclass
class KPI:
    mean_speed: Optional[float] = None
    mean_delay: Optional[float] = None
    throughput: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> "KPI":
        return KPI(**(d or {}))
    
@dataclass
class Artifacts:
    workspace: str
    net: Optional[str] = None
    routes: Optional[str] = None
    cfg: Optional[str] = None
    add: Optional[List[str]] = field(default_factory=list)
    
    def set(self, **kwargs) -> None:
        for k, v in kwargs.items():
            setattr(self, k, v)

    def ensure_workspace(self) -> str:
        os.makedirs(self.workspace, exist_ok=True)
        return self.workspace

@dataclass
class StepRecord:
    thought: str
    action: str
    params: Dict[str, Any]
    observation: Any
    kpi: Optional[KPI] = None
    ts: float = field(default_factory=lambda: time.time())
    idx: int = 0

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if self.kpi is not None:
            d["kpi"] = self.kpi.to_dict()
        return d

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> "StepRecord":
        return StepRecord(
            thought=d.get("thought", ""),
            action=d.get("action", ""),
            params=d.get("params") or {},
            observation=d.get("observation"),
            kpi=KPI.from_dict(d["kpi"]) if d.get("kpi") else None,
            ts=d.get("ts", time.time()),
            idx=int(d.get("idx", 0)),
        )

@dataclass
class AgentState:
    goal: str
    workspace: str
    artifacts: Artifacts
    history: List[StepRecord] = field(default_factory=list)
    context: Dict[str, Any] = field(default_factory=dict)  # osm_path / targets, etc.
    step_counter: int = 0
    last_kpi: Optional[KPI] = None
    
    pending_modification: bool = False
    last_mod_op: Optional[str] = None
    last_mod_target: Optional[str] = None
    
    @staticmethod
    def create(goal: str, workspace: str) -> "AgentState":
        artifacts = Artifacts(workspace=os.path.abspath(workspace))
        artifacts.ensure_workspace()
        return AgentState(goal=goal, workspace=artifacts.workspace, artifacts=artifacts)
    
    # bookkeeping
    def next_step_id(self) -> int:
        self.step_counter += 1
        return self.step_counter
    
    def add_record(self, thought: str, action: str, params: Dict[str, Any],
                observation: Any, kpi: Optional[KPI] = None) -> StepRecord:
        idx = self.next_step_id()
        rec = StepRecord(thought=thought, action=action, params=params,
                            observation=observation, kpi=kpi, idx=idx)
        self.history.append(rec)
        if kpi is not None:
            self.last_kpi = kpi
        return rec
    
    def set_artifact(self, **kwargs) -> None:
        self.artifacts.set(**kwargs)

    def get_last_kpi(self) -> Optional[KPI]:
        return self.last_kpi
