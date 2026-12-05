"""Object sets: named, saved queries over the ontology.

A definition is a dict of filters, all of which must hold:

    type        an entity type; its subtypes count too
    search      a name to screen against every name and alias (keeps match scores)
    threshold   minimum name similarity for `search` (default 0.75)
    datasets    asserted by any of these datasets, e.g. ["in_mha_banned"]
    list_kinds  currently on a list of any of these kinds, e.g. ["debarment"]
    state       Indian state or union territory code, e.g. "GJ": has an
                address, GSTIN or CIN there
    near        {"id": ..., "hops": N}: within N links of an object
    exposed     N: within N links of a listed object (0: listed itself)
    patterns    transaction patterns shown (patterns.py), e.g. ["fan_in"], or ["any"]
    props       {property: value}: has that current value
    ids         a fixed list of objects

Records merged by a confirmed match count once, under their merged id. A saved
set is re-evaluated each time it is used, so it follows the data.
"""

from __future__ import annotations

import json
from collections import deque

from . import functions, india, patterns
from .schema import SchemaError
from .store import CURRENT, Store, now

FILTERS = {"type", "search", "threshold", "datasets", "list_kinds", "state", "near", "exposed", "props", "ids",
           "patterns"}


def check(definition: dict) -> dict:
    """The definition with its filters checked; raises ValueError."""
    unknown = set(definition) - FILTERS
    if unknown:
        raise ValueError(f"unknown filter(s): {', '.join(sorted(unknown))}; filters are {', '.join(sorted(FILTERS))}")
    wanted = definition.get("patterns")
    if wanted:
        if not isinstance(wanted, list) or not set(wanted) <= set(patterns.PATTERNS) | {"any"}:
            raise ValueError(f"patterns: a list of any of {', '.join(patterns.PATTERNS)}, or [any]")
    state = definition.get("state")
    if state and state.upper() not in india.BY_CODE:
        raise ValueError(f"unknown state code {state!r}; codes are {', '.join(sorted(india.BY_CODE))}")
    return {k: v for k, v in definition.items() if v not in (None, "", [], {})}


def _within(g, starts: set[str], hops: int) -> set[str]:
    """Nodes within `hops` links of any start, not traveling through hubs."""
    seen = {s: 0 for s in starts if s in g.nodes}
    queue = deque(seen)
    while queue:
        node = queue.popleft()
        if seen[node] >= hops or (node not in starts and not g.ontology.pass_through(g.schema(node))):
            continue
        for step in g.adjacency.get(node, ()):
            if step.node not in seen:
                seen[step.node] = seen[node] + 1
                queue.append(step.node)
    return set(seen)


def _in_state(g, code: str) -> set[str]:
    """Objects with an address, registration, GSTIN or CIN in an Indian state."""
    state = india.BY_CODE[code.upper()].node_id
    places = {s.node for s in g.adjacency.get(state, ()) if not s.forward and s.edge in ("LOCATED_IN", "REGISTERED_IN")}
    found = set(places)
    for place in places:
        found |= {s.node for s in g.adjacency.get(place, ())
                  if not s.forward and s.edge in ("HAS_ADDRESS", "HAS_IDENTIFIER")}
    return found


def evaluate(ctx: functions.Context, definition: dict, limit: int | None = 200) -> dict:
    """The objects a definition selects: {"count": n, "items": [...]}, best matches or A to Z first."""
    definition = check(definition)
    g, store = ctx.graph, ctx.store
    scores: dict[str, float] = {}
    via: dict[str, str] = {}
    candidates: list[str] | None = None

    if ids := definition.get("ids"):
        candidates = list(dict.fromkeys(g.canonical(i) for i in ids if g.canonical(i) in g.nodes))
    if search := definition.get("search"):
        index = ctx.name_index
        ordered = []
        for match in index.search(search, limit=len(index), threshold=float(definition.get("threshold", 0.75))):
            node = g.canonical(match.key)
            if node in g.nodes and node not in scores:
                scores[node], via[node] = match.score, match.name
                ordered.append(node)
        keep = set(candidates) if candidates is not None else None
        candidates = [n for n in ordered if keep is None or n in keep]
    nodes = candidates if candidates is not None else list(g.nodes)

    if type_name := definition.get("type"):
        store.ontology.entity_type(type_name)
        nodes = [n for n in nodes if store.ontology.is_a(g.schema(n), type_name)]
    if datasets := definition.get("datasets"):
        asserted = {
            g.canonical(r["subject_id"]) for r in store.db.execute(
                f"SELECT DISTINCT s.subject_id FROM statements s JOIN datasets d ON d.id = s.dataset "
                f"WHERE s.prop = '$schema' AND s.dataset IN ({', '.join('?' * len(datasets))}) AND {CURRENT} "
                f"AND {store.vis()}",
                list(datasets))
        }
        nodes = [n for n in nodes if n in asserted]
    if kinds := definition.get("list_kinds"):
        wanted = set(kinds)
        nodes = [n for n in nodes if g.kinds(n) & wanted]
    if state := definition.get("state"):
        inside = _in_state(g, state)
        nodes = [n for n in nodes if n in inside]
    if near := definition.get("near"):
        start = g.canonical(near["id"])
        if start not in g.nodes:
            raise ValueError(f"no current object {near['id']!r}")
        around = _within(g, {start}, int(near.get("hops", 1))) - {start}
        nodes = [n for n in nodes if n in around]
    if wanted := definition.get("patterns"):
        showing = ctx.flows.nodes_with(None if "any" in wanted else set(wanted))
        nodes = [n for n in nodes if n in showing]
    if (hops := definition.get("exposed")) is not None:
        exposed = _within(g, set(g.designations), int(hops))
        nodes = [n for n in nodes if n in exposed]
    for prop, value in (definition.get("props") or {}).items():
        # Compare in the form values are stored in, e.g. enums in lower case. Types can
        # define the same property differently (a Case's status and an Alert's), so use
        # the filtered type's, or else every form any type accepts.
        typed = store.ontology.properties(type_name).get(prop) if type_name else None
        specs = [typed] if typed else list({id(p): p for name in store.ontology.entities
                                            for p in [store.ontology.properties(name).get(prop)] if p}.values())
        if not specs:
            raise ValueError(f"no type has a property {prop!r}")
        forms, problems = set(), []
        for spec in specs:
            try:
                forms.add(spec.clean(value))
            except SchemaError as exc:
                problems.append(str(exc))
        if not forms:
            raise ValueError(problems[0])
        having = {
            g.canonical(r["subject_id"]) for r in store.db.execute(
                f"SELECT s.subject_id FROM statements s JOIN datasets d ON d.id = s.dataset "
                f"WHERE s.prop = ? AND s.value IN ({', '.join('?' * len(forms))}) AND {CURRENT} AND {store.vis()}",
                (prop, *sorted(forms)))
        }
        nodes = [n for n in nodes if n in having]

    if not scores:
        nodes.sort(key=lambda n: (g.caption(n) or "").lower())
    items = []
    for node in nodes[:limit] if limit else nodes:
        item = {**ctx.label(node), "kinds": sorted(g.kinds(node))}
        if node in scores:
            item["score"] = scores[node]
            item["via"] = via[node]
        items.append(item)
    return {"count": len(nodes), "items": items}


# --- Saved sets --------------------------------------------------------------------

def save(store: Store, name: str, definition: dict, user: str, description: str = "") -> None:
    definition = check(definition)
    stamp = now()
    with store.transaction():
        store.db.execute(
            "INSERT INTO object_sets (name, description, definition, created_by, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (name) DO UPDATE SET description = excluded.description, "
            "definition = excluded.definition, updated_at = excluded.updated_at",
            (name, description, json.dumps(definition), user, stamp, stamp))


def get(store: Store, name: str) -> dict | None:
    row = store.db.execute("SELECT * FROM object_sets WHERE name = ?", (name,)).fetchone()
    return {**dict(row), "definition": json.loads(row["definition"])} if row else None


def all_sets(store: Store) -> list[dict]:
    return [{**dict(r), "definition": json.loads(r["definition"])}
            for r in store.db.execute("SELECT * FROM object_sets ORDER BY name")]


def delete(store: Store, name: str) -> bool:
    with store.transaction():
        return store.db.execute("DELETE FROM object_sets WHERE name = ?", (name,)).rowcount > 0
