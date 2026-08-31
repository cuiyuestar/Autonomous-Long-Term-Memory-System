# Query-Aware Graph Retrieval

ALTM 的生产 `prepare_turn -> build_context` 路径把 typed graph 作为混合召回的一个独立通道。该通道采用 CogniFold 风格的查询入口、意图加权 BFS、Personalized PageRank 和多因子评分，同时保留 ALTM 的 SQLite scope、MemoryUnit 证据映射、生命周期和 RRF。

## 1. 图形成

Graph worker 从增量 L2 证据抽取 User、Agent、Session、Event、Entity、Task、Intent、Time、Scene 和 Persona 节点，以及 causes、supports、triggers、part_of、deadline_for、supersedes 等关系。

边可以显式携带 `weight`。未提供时按关系类型赋默认结构权重：

| 关系 | 默认权重 |
|---|---:|
| causes、supports | 0.90 |
| triggers、has_intent | 0.80 |
| participates_in | 0.75 |
| part_of、sequential | 0.70 |
| derived_from、deadline_for、occurs_at、supersedes | 0.60 |
| related_to、conflicts | 0.50 |

`confidence` 独立表示本次关系证据可信度，不再同时充当结构权重。

## 2. 查询入口

Graph node FTS 在当前四级 scope 内选择最多 16 个种子。PPR personalization 在有效种子间均匀分配；BFS 入口分按 FTS 名次递减。入口只决定从哪里开始，不直接等于最终 MemoryUnit 排名。

## 3. 局部图

系统从种子展开最多 3 跳、512 个节点的局部子图，并构造两个视图：

- 有向视图供 PPR 使用，保留因果、支撑和时间关系的方向。
- 双向视图供 BFS 和最短解释路径使用，允许从结论回到证据或从证据找到结论。

Rejected edge 不进入任一传播视图。边的 PPR 有效权重为：

```text
effective_weight
  = edge.weight
  * edge.confidence
  * exp(-0.005 * edge_age_hours)
```

边时效只改变同一节点各条出边之间的质量分配，不删除历史关系。

## 4. 查询意图与 BFS

系统用中英文关键词把 Query 分为 temporal、causal、entity、belief 或 semantic。意图只调整 BFS 的关系偏好，不改写持久图。

例如 causal Query 使用：

```text
causes      2.0
triggers    1.5
supports    1.0
related_to  0.5
deadline    0.3
```

BFS 基础传播为：

```text
neighbor_score
  = parent_score
  * 0.70
  * intent_edge_multiplier
```

分数限制在 0 到 1。BFS 同时保留节点到入口的最短深度。

## 5. Personalized PageRank

PPR 在有向局部图上执行：

```text
p(t+1) = (1 - 0.85) * personalization + 0.85 * P^T * p(t)
```

无出边节点的质量重新分配给种子。最多迭代 50 次，L1 变化不超过 `1e-8` 时提前停止。

PPR 奖励高权重、多路径和查询邻近节点；BFS 保留入口匹配强度、跳数和关系意图。两者解决不同问题。

## 6. 多因子图相关度

节点基础分为：

```text
base = 0.60 * bfs_score + 0.40 * normalized_ppr
```

随后依次应用：

```text
node_relevance
  = base
  * text_factor
  * node_type_boost
  * 0.95^depth
```

- 图节点与 Query 有词法/局部向量匹配时，`text_factor = 1 + text_score`。
- 图扩展节点没有直接文本匹配时，`text_factor = 0.60`。
- Scene、Intent、Task、Persona 和 Time 获得不同类型加成。
- 超过 20 个候选时，对邻域高度重叠的节点施加最多 15% 的多样性折扣。
- 节点相关度低于 `0.10` 时不映射为召回候选。

## 7. MemoryUnit 映射与最终排序

每个图节点通过 `graph_node_evidence` 回到来源 MemoryUnit。一条 MemoryUnit 支持多个相关节点时，节点相关度累加。系统选择贡献最高的节点生成最短支持路径和逐项 score breakdown。

MemoryUnit 图分数归一化后再执行生命周期修正：

```text
retrieval_score
  = graph_relevance * review/status multipliers
  + bounded resident boost
```

Graph 候选按修正后的 retrieval score 重排，再以 `graph_ppr` 通道进入 RRF。RRF 合并 remote vector、local vector、FTS 和 Graph 排名后，再次执行生命周期修正并重新排序，确保多因子分数实际影响最终 Top-K。

## 8. 与 QueryEmergenceEngine 的区别

`QueryEmergenceEngine` 是独立管理接口：

- 先运行完整混合召回，取 MemoryUnit 作为种子。
- 沿直接绑定 MemoryUnit 的 graph edge 固定传播若干轮。
- 默认 `seed_limit=8`、`max_hops=2`、`min_graph_score=0.01`。

它适合显式检查“从已召回经验继续联想”的结果。生产 `build_context` 默认使用本文件描述的 typed graph BFS/PPR 通道，不会额外调用 `QueryEmergenceEngine`。
