"""Scoped heterogeneous graph retrieval with PPR and path explanations."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import cast

from altm.contracts import (
    MemoryStatus,
    MemoryUnit,
    RecallCandidate,
    RecallQuery,
    ScoreBreakdown,
)
from altm.lifecycle import adjust_retrieval_score
from altm.recall_policy import memory_matches_recall_session
from altm.retrieval.graph_scoring import (
    GraphAdjacency,
    GraphRetrievalPolicy,
    breadth_first_scores,
    build_graph_adjacencies,
    query_intent,
    score_graph_nodes,
)
from altm.storage import SQLiteMemoryStore


class HeterogeneousGraphRetriever:
    """Recall MemoryUnits through typed Entity/Temporal graph neighborhoods."""

    def __init__(
        self,
        store: SQLiteMemoryStore,
        policy: GraphRetrievalPolicy | None = None,
    ) -> None:
        self.store = store
        self.policy = policy or GraphRetrievalPolicy()

    def recall(self, query: RecallQuery) -> Sequence[RecallCandidate]:
        if self.store.scope is None:
            return []
        seeds = list(
            self.store.search_graph_nodes(
                query.text,
                limit=self.policy.seed_limit,
            )
        )
        if not seeds:
            return []
        seed_ids = [str(seed["id"]) for seed in seeds]
        raw_subgraph = self.store.get_graph_subgraph(
            seed_ids,
            max_hops=self.policy.max_hops,
            node_limit=self.policy.subgraph_node_limit,
        )
        nodes = _object_list(raw_subgraph.get("nodes"))
        edges = _object_list(raw_subgraph.get("edges"))
        if not nodes:
            return []

        nodes_by_id = {str(node["id"]): node for node in nodes}
        directed_adjacency, traversal_adjacency, edges_by_id = build_graph_adjacencies(
            edges,
            reference_time=datetime.now(UTC),
            edge_decay_rate_per_hour=self.policy.edge_decay_rate_per_hour,
        )
        personalization = _personalization(seed_ids, nodes_by_id)
        ranks = _personalized_page_rank(
            node_ids=list(nodes_by_id),
            adjacency=directed_adjacency,
            personalization=personalization,
            damping=self.policy.damping,
            max_iterations=self.policy.max_iterations,
            tolerance=self.policy.tolerance,
        )
        if not ranks:
            return []

        resolved_query_intent = query_intent(query.text)
        bfs_scores = breadth_first_scores(
            seed_ids=seed_ids,
            adjacency=traversal_adjacency,
            edges_by_id=edges_by_id,
            query_intent=resolved_query_intent,
            max_hops=self.policy.max_hops,
            decay_per_hop=self.policy.bfs_decay_per_hop,
        )
        node_relevance = score_graph_nodes(
            query_text=query.text,
            nodes_by_id=nodes_by_id,
            bfs_scores=bfs_scores,
            ppr_scores=ranks,
            adjacency=traversal_adjacency,
            policy=self.policy,
        )
        node_relevance_by_id = {
            score.node_id: score
            for score in node_relevance
        }
        memory_scores: dict[str, float] = {}
        memory_ppr_scores: dict[str, float] = {}
        memory_target_nodes: dict[str, str] = {}
        for node_score in node_relevance:
            if node_score.relevance_score < self.policy.min_relevance_score:
                continue
            node_id = node_score.node_id
            node = nodes_by_id[node_id]
            for memory_id in _string_list(node.get("evidence_memory_ids")):
                memory_scores[memory_id] = (
                    memory_scores.get(memory_id, 0.0) + node_score.relevance_score
                )
                memory_ppr_scores[memory_id] = (
                    memory_ppr_scores.get(memory_id, 0.0) + node_score.ppr_score
                )
                current_target = memory_target_nodes.get(memory_id)
                if (
                    current_target is None
                    or node_relevance_by_id[current_target].relevance_score
                    < node_score.relevance_score
                ):
                    memory_target_nodes[memory_id] = node_id

        if not memory_scores:
            return []
        max_score = max(memory_scores.values())
        candidates: list[RecallCandidate] = []
        candidate_graph_scores: dict[str, float] = {}
        for memory_id, graph_score in memory_scores.items():
            memory = self.store.get_memory_unit(memory_id)
            if memory is None or not _memory_allowed(memory, query):
                continue
            normalized_score = graph_score / max_score if max_score > 0 else 0.0
            retrieval_score = adjust_retrieval_score(memory, normalized_score)
            if retrieval_score < self.policy.min_relevance_score:
                continue
            candidate_graph_scores[memory_id] = graph_score
            target_node_id = memory_target_nodes[memory_id]
            target_score = node_relevance_by_id[target_node_id]
            path_node_ids, path_edge_ids = _shortest_path(
                seed_ids=seed_ids,
                target_node_id=target_node_id,
                adjacency=traversal_adjacency,
            )
            path_nodes = [
                _node_explanation(nodes_by_id[node_id])
                for node_id in path_node_ids
                if node_id in nodes_by_id
            ]
            path_edges = [
                _edge_explanation(edges_by_id[edge_id])
                for edge_id in path_edge_ids
                if edge_id in edges_by_id
            ]
            seed_types = {
                str(nodes_by_id[node_id].get("node_type"))
                for node_id in path_node_ids[:1]
                if node_id in nodes_by_id
            }
            matched_by = ["graph_ppr", "graph_subgraph"]
            if "entity" in seed_types:
                matched_by.append("graph_entity")
            if "time" in seed_types:
                matched_by.append("graph_temporal")
            candidates.append(
                RecallCandidate(
                    memory=memory,
                    score=ScoreBreakdown(
                        retrieval_score=retrieval_score,
                        resident_score=memory.score.resident_score,
                        structural=memory.score.structural,
                        recency=memory.score.recency,
                        access=memory.score.access,
                        semantic=memory_ppr_scores.get(memory_id, 0.0),
                        evidence_quality=memory.score.evidence_quality,
                    ),
                    matched_by=matched_by,
                    explanation=(
                        "Typed graph recall blended intent-aware breadth-first "
                        "propagation with personalized PageRank."
                    ),
                    metadata={
                        "graph": {
                            "seed_node_id": path_node_ids[0] if path_node_ids else None,
                            "target_node_id": target_node_id,
                            "query_intent": resolved_query_intent,
                            "ppr_score": memory_ppr_scores.get(memory_id, 0.0),
                            "graph_relevance_score": graph_score,
                            "normalized_graph_relevance_score": normalized_score,
                            "score_components": {
                                "bfs_score": target_score.bfs_score,
                                "normalized_ppr_score": target_score.ppr_score,
                                "text_score": target_score.text_score,
                                "type_boost": target_score.type_boost,
                                "depth": target_score.depth,
                                "depth_penalty": target_score.depth_penalty,
                                "node_relevance_score": target_score.relevance_score,
                                "lifecycle_adjusted_score": retrieval_score,
                            },
                            "nodes": path_nodes,
                            "edges": path_edges,
                        }
                    },
                )
            )
        candidates.sort(
            key=lambda candidate: (
                -(candidate.score.retrieval_score or 0.0),
                -candidate_graph_scores[candidate.memory.id],
                candidate.memory.id,
            )
        )
        return candidates[: query.top_k]


def _personalization(
    seed_ids: Sequence[str],
    nodes_by_id: dict[str, dict[str, object]],
) -> dict[str, float]:
    valid_seeds = list(
        dict.fromkeys(node_id for node_id in seed_ids if node_id in nodes_by_id)
    )
    if not valid_seeds:
        return {}
    seed_weight = 1.0 / float(len(valid_seeds))
    return dict.fromkeys(valid_seeds, seed_weight)


def _personalized_page_rank(
    node_ids: Sequence[str],
    adjacency: GraphAdjacency,
    personalization: dict[str, float],
    damping: float,
    max_iterations: int,
    tolerance: float,
) -> dict[str, float]:
    if not node_ids or not personalization:
        return {}
    ranks = {
        node_id: personalization.get(node_id, 0.0)
        for node_id in node_ids
    }
    for _ in range(max_iterations):
        dangling_mass = sum(
            ranks[node_id]
            for node_id in node_ids
            if not adjacency.get(node_id)
        )
        next_ranks = {
            node_id: (
                (1.0 - damping) * personalization.get(node_id, 0.0)
                + damping * dangling_mass * personalization.get(node_id, 0.0)
            )
            for node_id in node_ids
        }
        for node_id in node_ids:
            neighbors = adjacency.get(node_id, ())
            total_weight = sum(weight for _, _, weight in neighbors)
            if total_weight <= 0:
                continue
            for neighbor_id, _, weight in neighbors:
                next_ranks[neighbor_id] = next_ranks.get(neighbor_id, 0.0) + (
                    damping * ranks[node_id] * weight / total_weight
                )
        delta = sum(
            abs(next_ranks.get(node_id, 0.0) - ranks.get(node_id, 0.0))
            for node_id in node_ids
        )
        ranks = next_ranks
        if delta <= tolerance:
            break
    total = sum(ranks.values())
    if total <= 0:
        return {}
    return {node_id: score / total for node_id, score in ranks.items()}


def _shortest_path(
    seed_ids: Sequence[str],
    target_node_id: str,
    adjacency: GraphAdjacency,
) -> tuple[list[str], list[str]]:
    queue: deque[str] = deque()
    predecessor: dict[str, tuple[str, str] | None] = {}
    for seed_id in seed_ids:
        if seed_id in predecessor:
            continue
        predecessor[seed_id] = None
        queue.append(seed_id)
    while queue:
        node_id = queue.popleft()
        if node_id == target_node_id:
            break
        for neighbor_id, edge_id, _ in adjacency.get(node_id, ()):
            if neighbor_id in predecessor:
                continue
            predecessor[neighbor_id] = (node_id, edge_id)
            queue.append(neighbor_id)
    if target_node_id not in predecessor:
        return [target_node_id], []

    node_path = [target_node_id]
    edge_path: list[str] = []
    cursor = target_node_id
    while True:
        previous = predecessor[cursor]
        if previous is None:
            break
        parent_id, edge_id = previous
        node_path.append(parent_id)
        edge_path.append(edge_id)
        cursor = parent_id
    node_path.reverse()
    edge_path.reverse()
    return node_path, edge_path


def _memory_allowed(memory: MemoryUnit, query: RecallQuery) -> bool:
    if memory.status in {MemoryStatus.DELETED, MemoryStatus.TOMBSTONED}:
        return False
    if query.preferred_layers and memory.layer not in query.preferred_layers:
        return False
    if query.statuses and memory.status not in query.statuses:
        return False
    return memory_matches_recall_session(
        memory,
        query.session_id,
        query.cross_session_layers,
    )


def _object_list(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, object]] = []
    for item in cast(list[object], value):
        if isinstance(item, dict):
            result.append(
                {
                    str(key): nested
                    for key, nested in cast(
                        dict[object, object],
                        item,
                    ).items()
                }
            )
    return result


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in cast(list[object], value)]


def _node_explanation(node: dict[str, object]) -> dict[str, object]:
    return {
        "id": node["id"],
        "node_type": node.get("node_type"),
        "name": node.get("name"),
        "canonical_key": node.get("canonical_key"),
    }


def _edge_explanation(edge: dict[str, object]) -> dict[str, object]:
    return {
        "id": edge["id"],
        "source_node_id": edge.get("source_node_id"),
        "target_node_id": edge.get("target_node_id"),
        "edge_type": edge.get("edge_type"),
        "weight": edge.get("weight"),
        "confidence": edge.get("confidence"),
    }
