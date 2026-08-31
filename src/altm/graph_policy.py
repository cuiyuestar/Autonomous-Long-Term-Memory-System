"""Shared semantic weights for typed memory-graph edges."""

from __future__ import annotations

from collections.abc import Mapping

from altm.contracts import GraphEdgeType

GRAPH_EDGE_TYPE_WEIGHTS: Mapping[str, float] = {
    GraphEdgeType.CAUSES.value: 0.90,
    GraphEdgeType.SUPPORTS.value: 0.90,
    GraphEdgeType.TRIGGERS.value: 0.80,
    GraphEdgeType.HAS_INTENT.value: 0.80,
    GraphEdgeType.PARTICIPATES_IN.value: 0.75,
    GraphEdgeType.PART_OF.value: 0.70,
    GraphEdgeType.SEQUENTIAL.value: 0.70,
    GraphEdgeType.DERIVED_FROM.value: 0.60,
    GraphEdgeType.DEADLINE_FOR.value: 0.60,
    GraphEdgeType.OCCURS_AT.value: 0.60,
    GraphEdgeType.SUPERSEDES.value: 0.60,
    GraphEdgeType.RELATED_TO.value: 0.50,
    GraphEdgeType.CONFLICTS.value: 0.50,
}
DEFAULT_GRAPH_EDGE_WEIGHT = 0.50


def graph_edge_type_weight(edge_type: str | GraphEdgeType) -> float:
    """Return the default structural weight for one graph relationship type."""
    value = edge_type.value if isinstance(edge_type, GraphEdgeType) else edge_type
    return GRAPH_EDGE_TYPE_WEIGHTS.get(value, DEFAULT_GRAPH_EDGE_WEIGHT)
