from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from functools import lru_cache
from typing import Dict, List


TOKEN_RE = re.compile(r"[a-z0-9#]+")


@dataclass(frozen=True)
class EdgeRecord:
    edge_id: str
    name: str
    from_node: str
    to_node: str
    lane_count: int
    speed_limit_mps: float
    length_m: float

    @property
    def searchable_text(self) -> str:
        return " ".join(
            part for part in [
                self.edge_id,
                self.name,
                self.from_node,
                self.to_node,
            ] if part
        ).lower()


def _tokenize(text: str) -> List[str]:
    return TOKEN_RE.findall((text or "").lower())


def _safe_float(value: str | None, default: float = 0.0) -> float:
    try:
        return float(value or default)
    except (TypeError, ValueError):
        return default


def _safe_int(value: str | None, default: int = 0) -> int:
    try:
        return int(value or default)
    except (TypeError, ValueError):
        return default


@lru_cache(maxsize=16)
def _load_edges_cached(net_path: str, mtime: float) -> tuple[EdgeRecord, ...]:
    root = ET.parse(net_path).getroot()
    records: List[EdgeRecord] = []
    for edge in root.findall("edge"):
        edge_id = edge.get("id") or ""
        if not edge_id or edge_id.startswith(":"):
            continue
        lanes = edge.findall("lane")
        lane_count = len(lanes) if lanes else _safe_int(edge.get("numLanes"))
        speed_limit = _safe_float(edge.get("speed"))
        length = _safe_float(edge.get("length"))
        if lanes:
            if speed_limit <= 0:
                speed_limit = max(_safe_float(lane.get("speed")) for lane in lanes)
            if length <= 0:
                length = max(_safe_float(lane.get("length")) for lane in lanes)
        records.append(
            EdgeRecord(
                edge_id=edge_id,
                name=edge.get("name") or "",
                from_node=edge.get("from") or "",
                to_node=edge.get("to") or "",
                lane_count=lane_count,
                speed_limit_mps=speed_limit,
                length_m=length,
            )
        )
    return tuple(records)


def load_edge_records(net_path: str) -> List[EdgeRecord]:
    net_abs = os.path.abspath(net_path)
    mtime = os.path.getmtime(net_abs)
    return list(_load_edges_cached(net_abs, mtime))


def _score_edge(record: EdgeRecord, query: str, tokens: List[str]) -> float:
    query_lower = (query or "").lower().strip()
    searchable = record.searchable_text
    score = 0.0

    if query_lower:
        if record.name and record.name.lower() == query_lower:
            score += 50.0
        elif record.name and query_lower in record.name.lower():
            score += 30.0

        if record.edge_id.lower() == query_lower:
            score += 45.0
        elif query_lower in record.edge_id.lower():
            score += 20.0

    token_set = set(tokens)
    searchable_tokens = set(_tokenize(searchable))
    overlap = token_set.intersection(searchable_tokens)
    score += 6.0 * len(overlap)

    if record.name:
        name_tokens = set(_tokenize(record.name))
        score += 4.0 * len(token_set.intersection(name_tokens))

    return score


def retrieve_network_context(net_path: str, query: str, top_k: int = 8) -> Dict[str, object]:
    records = load_edge_records(net_path)
    tokens = _tokenize(query)
    if not records or not tokens:
        return {
            "net_path": os.path.abspath(net_path),
            "query": query,
            "matches": [],
            "total_edges": len(records),
        }

    scored = []
    for record in records:
        score = _score_edge(record, query, tokens)
        if score <= 0:
            continue
        scored.append((score, record))

    scored.sort(key=lambda item: (-item[0], item[1].edge_id))
    matches = []
    for score, record in scored[: max(1, top_k)]:
        matches.append(
            {
                "score": round(score, 2),
                "edge_id": record.edge_id,
                "name": record.name,
                "from_node": record.from_node,
                "to_node": record.to_node,
                "lane_count": record.lane_count,
                "speed_limit_mps": round(record.speed_limit_mps, 3),
                "length_m": round(record.length_m, 2),
            }
        )

    return {
        "net_path": os.path.abspath(net_path),
        "query": query,
        "matches": matches,
        "total_edges": len(records),
    }


def format_network_context_for_prompt(net_path: str, query: str, top_k: int = 8) -> str:
    retrieval = retrieve_network_context(net_path, query, top_k=top_k)
    matches = retrieval.get("matches") or []
    if not matches:
        return "Road Network Retrieval: no matching edges found."

    lines = ["Road Network Retrieval:"]
    for idx, match in enumerate(matches, start=1):
        road_name = match["name"] or "-"
        lines.append(
            f"- Match {idx}: edge_id={match['edge_id']}, "
            f"name={road_name}, "
            f"from={match['from_node']}, to={match['to_node']}, "
            f"lanes={match['lane_count']}, speed_limit_mps={match['speed_limit_mps']}"
        )
    return "\n".join(lines)
