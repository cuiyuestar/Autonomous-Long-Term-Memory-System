import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from altm.contracts import (  # noqa: E402
    GraphEdgeSpec,
    GraphEdgeType,
    GraphExtraction,
    GraphNodeSpec,
    GraphNodeType,
    LifecycleState,
    MemoryLayer,
    MemoryScope,
    MemoryStatus,
    MemoryUnit,
    RecallQuery,
    ScoreBreakdown,
)
from altm.retrieval import (  # noqa: E402
    FTSRetrievalEngine,
    GraphRetrievalPolicy,
    HeterogeneousGraphRetriever,
    reciprocal_rank_scores,
)
from altm.retrieval.graph_scoring import build_graph_adjacencies  # noqa: E402
from altm.storage import SQLiteMemoryStore  # noqa: E402
from altm.utils import sha256_text, utc_now_iso  # noqa: E402


class GraphRetrievalTest(unittest.TestCase):
    def test_temporal_ppr_returns_memory_with_minimal_supporting_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = _store(Path(tmpdir) / "memory.sqlite3", "agent-a")
            memory = _memory(
                "release-task",
                "Release ALTM before the planned date.",
                store.scope,
            )
            store.put_memory_unit(memory)
            store.put_graph_extraction(_graph(memory.id), model="graph-model")

            candidates = HeterogeneousGraphRetriever(store).recall(
                RecallQuery(text="What is due on 2026-09-01?", top_k=5)
            )

            self.assertEqual([candidate.memory.id for candidate in candidates], [memory.id])
            candidate = candidates[0]
            self.assertIn("graph_ppr", candidate.matched_by)
            self.assertIn("graph_temporal", candidate.matched_by)
            graph = candidate.metadata["graph"]
            self.assertEqual(
                [edge["edge_type"] for edge in graph["edges"]],
                ["deadline_for"],
            )
            self.assertEqual(len(graph["nodes"]), 2)

    def test_entity_alias_hits_graph_and_default_rrf_recall(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = _store(Path(tmpdir) / "memory.sqlite3", "agent-a")
            memory = _memory(
                "release-task",
                "The release task is active.",
                store.scope,
            )
            store.put_memory_unit(memory)
            store.put_graph_extraction(_graph(memory.id), model="graph-model")

            candidates = FTSRetrievalEngine(store).recall(
                RecallQuery(text="Advanced Long-Term Memory", top_k=5)
            )

            self.assertEqual(candidates[0].memory.id, memory.id)
            self.assertIn("graph_ppr", candidates[0].matched_by)
            self.assertEqual(
                candidates[0].metadata["rank_fusion"]["strategy"],
                "rrf",
            )
            self.assertEqual(
                candidates[0].metadata["graph"]["edges"][0]["edge_type"],
                "related_to",
            )

    def test_graph_recall_is_agent_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "memory.sqlite3"
            owner = _store(db_path, "agent-a")
            other = _store(db_path, "agent-b")
            memory = _memory("private-task", "Private release task.", owner.scope)
            owner.put_memory_unit(memory)
            owner.put_graph_extraction(_graph(memory.id), model="graph-model")

            recalled = HeterogeneousGraphRetriever(other).recall(
                RecallQuery(text="Advanced Long-Term Memory", top_k=5)
            )

            self.assertEqual(recalled, [])

    def test_canonical_node_retains_evidence_across_extractions(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = _store(Path(tmpdir) / "memory.sqlite3", "agent-a")
            first = _memory("first", "First ALTM observation.", store.scope)
            second = _memory("second", "Second ALTM observation.", store.scope)
            store.put_memory_units([first, second])
            store.put_graph_extraction(
                _entity_only_graph(first.id),
                model="graph-model",
            )
            store.put_graph_extraction(
                _entity_only_graph(second.id),
                model="graph-model",
            )

            nodes = store.search_graph_nodes("ALTM", limit=5)

            self.assertEqual(len(nodes), 1)
            self.assertEqual(
                set(nodes[0]["evidence_memory_ids"]),
                {first.id, second.id},
            )

    def test_query_intent_bfs_and_ppr_use_typed_edge_weights(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = _store(Path(tmpdir) / "memory.sqlite3", "agent-a")
            related = _memory("related", "Generic related context.", store.scope)
            supported = _memory(
                "supported",
                "Supported but compressed context.",
                store.scope,
                status=MemoryStatus.COMPRESSED,
            )
            causal = _memory(
                "causal",
                "A causal dependency unavailable in the query text.",
                store.scope,
                resident_score=1.0,
            )
            store.put_memory_units([related, supported, causal])
            result = store.put_graph_extraction(
                _multi_factor_graph(related.id, supported.id, causal.id),
                model="graph-model",
            )

            candidates = HeterogeneousGraphRetriever(store).recall(
                RecallQuery(text="Why did ORION fail?", top_k=5)
            )

            by_id = {candidate.memory.id: candidate for candidate in candidates}
            edges = {
                str(edge["edge_type"]): edge
                for edge in store.list_graph_edges()
                if edge["id"] in result["edge_ids"]
            }
            self.assertEqual(edges["causes"]["weight"], 0.9)
            self.assertEqual(edges["supports"]["weight"], 0.4)
            self.assertEqual(edges["related_to"]["weight"], 0.5)
            self.assertEqual(candidates[0].memory.id, causal.id)
            self.assertEqual(by_id[causal.id].metadata["graph"]["query_intent"], "causal")
            self.assertGreater(
                by_id[causal.id].metadata["graph"]["score_components"]["bfs_score"],
                by_id[related.id].metadata["graph"]["score_components"]["bfs_score"],
            )
            self.assertGreater(
                by_id[causal.id].score.retrieval_score or 0.0,
                by_id[supported.id].score.retrieval_score or 0.0,
            )

    def test_graph_relevance_threshold_can_abstain_from_indirect_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = _store(Path(tmpdir) / "memory.sqlite3", "agent-a")
            memory = _memory("indirect", "Indirect graph evidence.", store.scope)
            store.put_memory_unit(memory)
            store.put_graph_extraction(
                _indirect_graph(memory.id),
                model="graph-model",
            )

            candidates = HeterogeneousGraphRetriever(
                store,
                GraphRetrievalPolicy(min_relevance_score=0.95),
            ).recall(RecallQuery(text="ORION anchor", top_k=5))

            self.assertEqual(candidates, [])

    def test_graph_policy_rejects_invalid_blend_weights(self) -> None:
        with self.assertRaisesRegex(ValueError, "must sum to 1.0"):
            GraphRetrievalPolicy(bfs_weight=0.8, ppr_weight=0.4)

    def test_ppr_edge_weight_includes_relationship_age(self) -> None:
        reference_time = datetime(2026, 8, 31, tzinfo=UTC)
        directed, _, _ = build_graph_adjacencies(
            [
                _stored_edge(
                    "recent",
                    "recent-target",
                    reference_time,
                ),
                _stored_edge(
                    "old",
                    "old-target",
                    reference_time - timedelta(hours=100),
                ),
            ],
            reference_time=reference_time,
            edge_decay_rate_per_hour=0.005,
        )

        weights = {
            target_id: weight
            for target_id, _, weight in directed["seed"]
        }
        self.assertAlmostEqual(weights["recent-target"], 1.0)
        self.assertAlmostEqual(weights["old-target"], 0.6065306597)

    def test_reciprocal_rank_fusion_is_deterministic(self) -> None:
        scores = reciprocal_rank_scores(
            [
                ["a", "b", "c"],
                ["b", "a"],
                ["a", "a"],
            ],
            rank_constant=60,
        )

        self.assertGreater(scores["a"], scores["b"])
        self.assertGreater(scores["b"], scores["c"])
        self.assertAlmostEqual(
            scores["a"],
            (1 / 61) + (1 / 62) + (1 / 61),
        )


def _store(db_path: Path, agent_id: str) -> SQLiteMemoryStore:
    store = SQLiteMemoryStore(db_path, scope=_scope(agent_id))
    store.initialize()
    return store


def _scope(agent_id: str) -> MemoryScope:
    return MemoryScope(
        tenant_id="tenant",
        workspace_id="workspace",
        user_id="user",
        agent_id=agent_id,
    )


def _memory(
    memory_id: str,
    content: str,
    scope: MemoryScope | None,
    status: MemoryStatus = MemoryStatus.ACTIVE,
    resident_score: float = 0.0,
) -> MemoryUnit:
    if scope is None:
        raise AssertionError("test store must have scope")
    now = utc_now_iso()
    return MemoryUnit(
        id=memory_id,
        scope=scope,
        layer=MemoryLayer.L2,
        lifecycle_state=LifecycleState.SHORT,
        status=status,
        content=content,
        content_hash=sha256_text(content),
        summary=content,
        created_at=now,
        updated_at=now,
        score=ScoreBreakdown(resident_score=resident_score),
        metadata={"session_id": "session"},
    )


def _graph(memory_id: str) -> GraphExtraction:
    return GraphExtraction(
        nodes=[
            GraphNodeSpec(
                local_id="entity",
                node_type=GraphNodeType.ENTITY,
                name="ALTM",
                canonical_key="entity:altm",
                attributes={"aliases": ["Advanced Long-Term Memory"]},
            ),
            GraphNodeSpec(
                local_id="task",
                node_type=GraphNodeType.TASK,
                name="Release ALTM",
                canonical_key="task:release-altm",
                memory_unit_id=memory_id,
                attributes={"status": "active"},
            ),
            GraphNodeSpec(
                local_id="time",
                node_type=GraphNodeType.TIME,
                name="2026-09-01",
                canonical_key="time:2026-09-01",
                attributes={"iso": "2026-09-01"},
            ),
        ],
        edges=[
            GraphEdgeSpec(
                source_local_id="entity",
                target_local_id="task",
                edge_type=GraphEdgeType.RELATED_TO,
                confidence=0.95,
            ),
            GraphEdgeSpec(
                source_local_id="time",
                target_local_id="task",
                edge_type=GraphEdgeType.DEADLINE_FOR,
                confidence=0.97,
            ),
        ],
        evidence_memory_ids=[memory_id],
        confidence=0.96,
    )


def _multi_factor_graph(
    related_memory_id: str,
    supported_memory_id: str,
    causal_memory_id: str,
) -> GraphExtraction:
    return GraphExtraction(
        nodes=[
            GraphNodeSpec(
                local_id="seed",
                node_type=GraphNodeType.EVENT,
                name="ORION failure",
                canonical_key="event:orion-failure",
            ),
            GraphNodeSpec(
                local_id="related",
                node_type=GraphNodeType.EVENT,
                name="Generic related context",
                canonical_key="event:related",
                memory_unit_id=related_memory_id,
            ),
            GraphNodeSpec(
                local_id="supported",
                node_type=GraphNodeType.EVENT,
                name="Supported context",
                canonical_key="event:supported",
                memory_unit_id=supported_memory_id,
            ),
            GraphNodeSpec(
                local_id="causal",
                node_type=GraphNodeType.EVENT,
                name="Causal dependency",
                canonical_key="event:causal",
                memory_unit_id=causal_memory_id,
            ),
        ],
        edges=[
            GraphEdgeSpec(
                source_local_id="seed",
                target_local_id="related",
                edge_type=GraphEdgeType.RELATED_TO,
                confidence=1.0,
            ),
            GraphEdgeSpec(
                source_local_id="seed",
                target_local_id="supported",
                edge_type=GraphEdgeType.SUPPORTS,
                weight=0.4,
                confidence=1.0,
            ),
            GraphEdgeSpec(
                source_local_id="seed",
                target_local_id="causal",
                edge_type=GraphEdgeType.CAUSES,
                confidence=1.0,
            ),
        ],
        evidence_memory_ids=[
            related_memory_id,
            supported_memory_id,
            causal_memory_id,
        ],
        confidence=1.0,
    )


def _indirect_graph(memory_id: str) -> GraphExtraction:
    return GraphExtraction(
        nodes=[
            GraphNodeSpec(
                local_id="seed",
                node_type=GraphNodeType.ENTITY,
                name="ORION anchor",
                canonical_key="entity:orion-anchor",
            ),
            GraphNodeSpec(
                local_id="indirect",
                node_type=GraphNodeType.EVENT,
                name="Indirect evidence",
                canonical_key="event:indirect",
                memory_unit_id=memory_id,
            ),
        ],
        edges=[
            GraphEdgeSpec(
                source_local_id="seed",
                target_local_id="indirect",
                edge_type=GraphEdgeType.RELATED_TO,
                confidence=1.0,
            )
        ],
        evidence_memory_ids=[memory_id],
        confidence=1.0,
    )


def _entity_only_graph(memory_id: str) -> GraphExtraction:
    return GraphExtraction(
        nodes=[
            GraphNodeSpec(
                local_id="entity",
                node_type=GraphNodeType.ENTITY,
                name="ALTM",
                canonical_key="entity:altm",
                memory_unit_id=memory_id,
            )
        ],
        edges=[],
        evidence_memory_ids=[memory_id],
        confidence=0.9,
    )


def _stored_edge(
    edge_id: str,
    target_node_id: str,
    created_at: datetime,
) -> dict[str, object]:
    return {
        "id": edge_id,
        "source_node_id": "seed",
        "target_node_id": target_node_id,
        "edge_type": GraphEdgeType.RELATED_TO.value,
        "weight": 1.0,
        "confidence": 1.0,
        "metadata": {},
        "created_at": created_at.isoformat(),
    }


if __name__ == "__main__":
    unittest.main()
