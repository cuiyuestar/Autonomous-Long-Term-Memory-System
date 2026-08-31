"""CogniFold-style multi-factor scoring for typed graph retrieval."""

from __future__ import annotations

import json
import math
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from altm.contracts import GraphNodeType
from altm.retrieval.local_vector import cosine_similarity, tokenize_for_local_vector

GraphAdjacency = dict[str, list[tuple[str, str, float]]]


@dataclass(frozen=True)
class GraphRetrievalPolicy:
    """Query-aware graph traversal and ranking policy."""

    seed_limit: int = 16
    max_hops: int = 3
    subgraph_node_limit: int = 512
    damping: float = 0.85
    max_iterations: int = 50
    tolerance: float = 1e-8
    min_ppr_score: float = 1e-8
    bfs_decay_per_hop: float = 0.70
    bfs_weight: float = 0.60
    ppr_weight: float = 0.40
    edge_decay_rate_per_hour: float = 0.005
    non_match_penalty: float = 0.60
    depth_penalty_factor: float = 0.95
    min_relevance_score: float = 0.10

    def __post_init__(self) -> None:
        if not math.isclose(self.bfs_weight + self.ppr_weight, 1.0, rel_tol=1e-9):
            raise ValueError("Graph BFS and PPR weights must sum to 1.0")
        unit_interval = {
            "damping": self.damping,
            "bfs_decay_per_hop": self.bfs_decay_per_hop,
            "bfs_weight": self.bfs_weight,
            "ppr_weight": self.ppr_weight,
            "non_match_penalty": self.non_match_penalty,
            "depth_penalty_factor": self.depth_penalty_factor,
            "min_relevance_score": self.min_relevance_score,
        }
        for name, value in unit_interval.items():
            if not 0.0 <= value <= 1.0:
                raise ValueError("%s must be between 0 and 1" % name)
        if self.edge_decay_rate_per_hour < 0:
            raise ValueError("Graph edge decay rate must not be negative")


@dataclass(frozen=True)
class NodeRelevance:
    """Auditable query-time score components for one graph node."""

    node_id: str
    depth: int
    bfs_score: float
    ppr_score: float
    text_score: float
    type_boost: float
    depth_penalty: float
    relevance_score: float


_NODE_TYPE_BOOSTS = {
    GraphNodeType.SCENE.value: 1.30,
    GraphNodeType.INTENT.value: 1.20,
    GraphNodeType.TASK.value: 1.15,
    GraphNodeType.PERSONA.value: 1.10,
    GraphNodeType.TIME.value: 1.10,
}

_INTENT_EDGE_WEIGHTS: dict[str, dict[str, float]] = {
    "temporal": {
        "causes": 1.5,
        "deadline_for": 2.0,
        "occurs_at": 2.0,
        "sequential": 1.5,
        "triggers": 0.5,
        "related_to": 0.3,
    },
    "causal": {
        "causes": 2.0,
        "triggers": 1.5,
        "supports": 1.0,
        "related_to": 0.5,
        "deadline_for": 0.3,
        "occurs_at": 0.5,
    },
    "entity": {
        "participates_in": 1.5,
        "supports": 1.5,
        "part_of": 1.0,
        "related_to": 1.0,
        "causes": 0.5,
        "triggers": 0.5,
    },
    "belief": {
        "supports": 2.0,
        "conflicts": 1.5,
        "supersedes": 1.5,
        "related_to": 0.3,
        "causes": 0.5,
    },
    "semantic": {
        "related_to": 1.2,
        "derived_from": 1.2,
        "part_of": 1.0,
        "supports": 1.0,
        "causes": 0.8,
        "triggers": 0.8,
        "deadline_for": 0.5,
        "occurs_at": 0.5,
    },
}


def build_graph_adjacencies(
    edges: Sequence[dict[str, object]],
    reference_time: datetime,
    edge_decay_rate_per_hour: float,
) -> tuple[GraphAdjacency, GraphAdjacency, dict[str, dict[str, object]]]:
    """Build directed PPR and bidirectional traversal views over accepted edges."""
    directed: GraphAdjacency = {}
    traversal: GraphAdjacency = {}
    edges_by_id: dict[str, dict[str, object]] = {}
    for edge in edges:
        metadata = edge.get("metadata")
        if (
            isinstance(metadata, dict)
            and cast(dict[object, object], metadata).get("review_status")
            == "rejected"
        ):
            continue
        edge_id = str(edge["id"])
        source_id = str(edge["source_node_id"])
        target_id = str(edge["target_node_id"])
        weight = max(
            0.0,
            _float_value(edge.get("weight"))
            * _float_value(edge.get("confidence"))
            * _edge_recency_factor(
                edge.get("created_at"),
                reference_time,
                edge_decay_rate_per_hour,
            ),
        )
        if weight <= 0:
            continue
        edges_by_id[edge_id] = edge
        directed.setdefault(source_id, []).append((target_id, edge_id, weight))
        traversal.setdefault(source_id, []).append((target_id, edge_id, weight))
        traversal.setdefault(target_id, []).append((source_id, edge_id, weight))
    for values in directed.values():
        values.sort(key=lambda item: (item[0], item[1]))
    for values in traversal.values():
        values.sort(key=lambda item: (item[0], item[1]))
    return directed, traversal, edges_by_id


def breadth_first_scores(
    seed_ids: Sequence[str],
    adjacency: GraphAdjacency,
    edges_by_id: dict[str, dict[str, object]],
    query_intent: str,
    max_hops: int,
    decay_per_hop: float,
) -> dict[str, tuple[int, float]]:
    """Propagate ranked entry scores over both edge directions with intent weights."""
    valid_seeds = list(dict.fromkeys(seed_ids))
    seed_count = len(valid_seeds)
    if seed_count == 0:
        return {}

    queue: deque[tuple[str, int, float]] = deque()
    visited: dict[str, tuple[int, float]] = {}
    for rank, node_id in enumerate(valid_seeds):
        score = 1.0 if seed_count == 1 else 1.0 - rank / float(seed_count + 1)
        queue.append((node_id, 0, score))
        visited[node_id] = (0, score)

    while queue:
        node_id, depth, score = queue.popleft()
        if depth >= max_hops:
            continue
        for neighbor_id, edge_id, _ in adjacency.get(node_id, ()):
            edge = edges_by_id[edge_id]
            edge_multiplier = _intent_edge_multiplier(
                query_intent,
                str(edge.get("edge_type", "")),
            )
            neighbor_score = _clamp(score * decay_per_hop * edge_multiplier)
            existing = visited.get(neighbor_id)
            if existing is None:
                visited[neighbor_id] = (depth + 1, neighbor_score)
                queue.append((neighbor_id, depth + 1, neighbor_score))
            elif existing[1] < neighbor_score:
                visited[neighbor_id] = (min(existing[0], depth + 1), neighbor_score)
    return visited


def score_graph_nodes(
    query_text: str,
    nodes_by_id: dict[str, dict[str, object]],
    bfs_scores: dict[str, tuple[int, float]],
    ppr_scores: dict[str, float],
    adjacency: GraphAdjacency,
    policy: GraphRetrievalPolicy,
) -> list[NodeRelevance]:
    """Blend BFS and PPR before applying text, type, depth, and diversity factors."""
    max_ppr = max(ppr_scores.values(), default=0.0)
    scored: list[NodeRelevance] = []
    for node_id, (depth, bfs_score) in bfs_scores.items():
        node = nodes_by_id.get(node_id)
        if node is None:
            continue
        raw_ppr = ppr_scores.get(node_id, 0.0)
        normalized_ppr = (
            raw_ppr / max_ppr
            if raw_ppr >= policy.min_ppr_score and max_ppr > 0
            else 0.0
        )
        blended = policy.bfs_weight * bfs_score + policy.ppr_weight * normalized_ppr
        text_score = _node_text_score(query_text, node)
        text_factor = (
            1.0 + text_score
            if text_score > 0
            else policy.non_match_penalty
        )
        type_boost = _NODE_TYPE_BOOSTS.get(str(node.get("node_type")), 1.0)
        depth_penalty = policy.depth_penalty_factor**depth
        relevance = _clamp(blended * text_factor * type_boost * depth_penalty)
        scored.append(
            NodeRelevance(
                node_id=node_id,
                depth=depth,
                bfs_score=bfs_score,
                ppr_score=normalized_ppr,
                text_score=text_score,
                type_boost=type_boost,
                depth_penalty=depth_penalty,
                relevance_score=relevance,
            )
        )
    return _apply_diversity_penalty(scored, adjacency)


def query_intent(query: str) -> str:
    """Classify the query into the relationship view used by BFS traversal."""
    normalized = query.casefold()
    keyword_groups = (
        (
            "belief",
            (
                "think",
                "believe",
                "know",
                "expect",
                "opinion",
                "认为",
                "相信",
                "知道",
                "偏好",
            ),
        ),
        (
            "temporal",
            (
                "when",
                "what time",
                "what date",
                "before",
                "after",
                "deadline",
                "什么时候",
                "何时",
                "日期",
                "时间",
                "截止",
            ),
        ),
        (
            "causal",
            (
                "why",
                "because",
                "cause",
                "reason",
                "due to",
                "为什么",
                "原因",
                "导致",
                "由于",
            ),
        ),
        (
            "entity",
            (
                "who",
                "where",
                "which person",
                "what place",
                "谁",
                "哪里",
                "哪个人",
                "什么地方",
            ),
        ),
    )
    for intent, keywords in keyword_groups:
        if any(keyword in normalized for keyword in keywords):
            return intent
    return "semantic"


def _apply_diversity_penalty(
    scores: Sequence[NodeRelevance],
    adjacency: GraphAdjacency,
) -> list[NodeRelevance]:
    if len(scores) <= 20:
        return sorted(scores, key=lambda item: (-item.relevance_score, item.node_id))

    neighbors = {
        score.node_id: {
            neighbor_id
            for neighbor_id, _, _ in adjacency.get(score.node_id, ())
        }
        for score in scores
    }
    selected_neighborhoods: list[set[str]] = []
    adjusted: list[NodeRelevance] = []
    for score in sorted(scores, key=lambda item: (-item.relevance_score, item.node_id)):
        neighborhood = neighbors[score.node_id]
        max_overlap = 0.0
        for selected in selected_neighborhoods:
            union = neighborhood | selected
            if union:
                max_overlap = max(
                    max_overlap,
                    len(neighborhood & selected) / float(len(union)),
                )
        relevance = score.relevance_score
        if max_overlap > 0.5:
            relevance *= 1.0 - 0.15 * max_overlap
        adjusted.append(
            NodeRelevance(
                node_id=score.node_id,
                depth=score.depth,
                bfs_score=score.bfs_score,
                ppr_score=score.ppr_score,
                text_score=score.text_score,
                type_boost=score.type_boost,
                depth_penalty=score.depth_penalty,
                relevance_score=relevance,
            )
        )
        selected_neighborhoods.append(neighborhood)
    return sorted(adjusted, key=lambda item: (-item.relevance_score, item.node_id))


def _node_text_score(query_text: str, node: dict[str, object]) -> float:
    node_text = " ".join(
        value
        for value in (
            str(node.get("name") or ""),
            str(node.get("canonical_key") or ""),
            json.dumps(node.get("data") or {}, ensure_ascii=False, sort_keys=True),
        )
        if value
    )
    return cosine_similarity(
        tokenize_for_local_vector(query_text),
        tokenize_for_local_vector(node_text),
    )


def _intent_edge_multiplier(query_intent: str, edge_type: str) -> float:
    return _INTENT_EDGE_WEIGHTS.get(
        query_intent,
        _INTENT_EDGE_WEIGHTS["semantic"],
    ).get(edge_type, 1.0)


def _edge_recency_factor(
    created_at_value: object,
    reference_time: datetime,
    decay_rate_per_hour: float,
) -> float:
    if decay_rate_per_hour <= 0 or not isinstance(created_at_value, str):
        return 1.0
    try:
        created_at = datetime.fromisoformat(created_at_value.replace("Z", "+00:00"))
    except ValueError:
        return 1.0
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    else:
        created_at = created_at.astimezone(UTC)
    age_hours = max(0.0, (reference_time - created_at).total_seconds() / 3600.0)
    return math.exp(-decay_rate_per_hour * age_hours)


def _float_value(value: object) -> float:
    return float(value) if isinstance(value, (int, float)) else 0.0


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))
