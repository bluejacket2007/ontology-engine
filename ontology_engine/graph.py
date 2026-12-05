"""Graph queries: networks, paths and exposure to designated entities.

The graph is loaded into memory from the store. Records joined by SAME_AS
edges are merged into one node. Hub types that the ontology marks
`pass_through: false` (countries, cities, sanctions programs) can be reached
but never traveled through, so two people born in the same country are not
connected by that. Only current statements count unless `include_stale` is set.

A listing whose end date has passed, such as a lapsed debarment, is kept in
`expired` and does not count as exposure.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from datetime import date

from .store import CURRENT, SAME_AS, Store

DESIGNATION = "DESIGNATED_UNDER"


@dataclass(frozen=True)
class Step:
    edge: str  # relationship type
    forward: bool  # traveled from the edge's source to its target
    node: str  # node reached
    confidence: float


@dataclass(frozen=True)
class Hit:
    node: str
    distance: int
    path: tuple[Step, ...]

    @property
    def confidence(self) -> float:
        """Product of the confidence of each edge on the path."""
        return math.prod(step.confidence for step in self.path)


class Graph:
    def __init__(self, store: Store, include_stale: bool = False):
        self.ontology = store.ontology
        self.nodes: dict[str, tuple[str, str]] = {
            row["id"]: (row["schema"], row["caption"])
            for row in store.entities()
            if include_stale or row["current"]
        }
        edges = [
            row for row in store.edges()
            if (include_stale or row["current"])
            and row["source_id"] in self.nodes and row["target_id"] in self.nodes
        ]
        self._groups = store.same_as_groups(include_stale)
        for members in {tuple(m) for m in self._groups.values()}:
            # A merged node takes the most specific type its records agree on.
            self.nodes[members[0]] = store.summary(list(members))
        self.adjacency: dict[str, list[Step]] = {}
        # Canonical node -> ids of the programs it is listed under, now and in the past.
        self.designations: dict[str, set[str]] = {}
        self.expired: dict[str, set[str]] = {}
        today = date.today().isoformat()
        for edge in edges:
            if edge["schema"] == SAME_AS:
                continue
            source, target = self.canonical(edge["source_id"]), self.canonical(edge["target_id"])
            if source == target:
                continue
            confidence = edge["confidence"]
            self.adjacency.setdefault(source, []).append(Step(edge["schema"], True, target, confidence))
            self.adjacency.setdefault(target, []).append(Step(edge["schema"], False, source, confidence))
            if edge["schema"] == DESIGNATION:
                lapsed = edge["valid_to"] is not None and edge["valid_to"] < today
                (self.expired if lapsed else self.designations).setdefault(source, set()).add(edge["target_id"])
        for node, programs in self.designations.items():
            if node in self.expired:
                self.expired[node] -= programs
        self.list_kinds: dict[str, str] = {
            row["subject_id"]: row["value"]
            for row in store.db.execute(
                f"SELECT s.subject_id, s.value FROM statements s JOIN datasets d ON d.id = s.dataset "
                f"WHERE s.prop = 'list_kind' AND {CURRENT} AND {store.vis()}")
        }

    # --- Merged records -----------------------------------------------------

    def canonical(self, node_id: str) -> str:
        """The id of the node a record is merged into: the smallest id in its group."""
        return self._groups.get(node_id, [node_id])[0]

    @property
    def groups(self) -> dict[str, list[str]]:
        """Records joined by SAME_AS, as Store.same_as_groups gives them."""
        return self._groups

    def members(self, node_id: str) -> list[str]:
        """All record ids merged into the same node as `node_id`."""
        return self._groups.get(node_id, [node_id])

    def schema(self, node_id: str) -> str:
        return self.nodes[node_id][0]

    def caption(self, node_id: str) -> str:
        return self.nodes[node_id][1]

    def list_kind(self, program_id: str) -> str:
        """What kind of list a program is; lists that do not say are sanctions lists."""
        return self.list_kinds.get(program_id, "sanctions")

    def kinds(self, node_id: str) -> set[str]:
        """Kinds of list a node is currently on."""
        return {self.list_kind(p) for p in self.designations.get(self.canonical(node_id), ())}

    # --- Traversal ----------------------------------------------------------

    def walk(self, start: str, max_hops: int) -> dict[str, Hit]:
        """A shortest path from `start` to every node within `max_hops`."""
        start = self.canonical(start)
        hits = {start: Hit(start, 0, ())}
        queue = deque([start])
        while queue:
            node = queue.popleft()
            hit = hits[node]
            if hit.distance >= max_hops:
                continue
            if node != start and not self.ontology.pass_through(self.schema(node)):
                continue
            for step in self.adjacency.get(node, ()):
                if step.node not in hits:
                    hits[step.node] = Hit(step.node, hit.distance + 1, hit.path + (step,))
                    queue.append(step.node)
        return hits

    def network(self, node_id: str, hops: int = 1) -> list[Hit]:
        """Nodes within `hops` of a node, nearest first."""
        hits = [h for h in self.walk(node_id, hops).values() if h.distance > 0]
        return sorted(hits, key=lambda h: (h.distance, self.schema(h.node), self.caption(h.node)))

    def path(self, a: str, b: str, max_hops: int = 6) -> Hit | None:
        """A shortest path from `a` to `b`, or None if there is none within `max_hops`."""
        return self.walk(a, max_hops).get(self.canonical(b))

    def exposure(self, node_id: str, max_hops: int = 3) -> list[Hit]:
        """Designated entities within `max_hops`, nearest and most certain first.

        Distance 0 means the node itself is designated.
        """
        hits = [h for n, h in self.walk(node_id, max_hops).items() if n in self.designations]
        return sorted(hits, key=lambda h: (h.distance, -h.confidence, self.caption(h.node)))
