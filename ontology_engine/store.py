"""SQLite graph store built from statements that carry their provenance.

Every fact is a statement: (subject, property, value) plus the dataset and
source record it came from, a confidence score, when it was true in the world
(valid_from/valid_to) and when our sources asserted it (first_seen/last_seen).
The special property `$schema` records that an entity or edge exists and its
type, so even "this link exists" has a source.

The `entities` and `edges` tables are indexes over the statements: they hold
each node's resolved type and caption, and each edge's endpoints, for fast
traversal.

For snapshot datasets, which restate everything on each run, a statement is
current when the latest run asserted it. Statements a source has stopped
asserting (for example, a delisted entity) stay in the store, marked not
current, so history is never lost. Statements from other datasets stay
current.

A restricted view (Store.restricted) reads only the statements of some
datasets: those a user's markings let them see (see security.py). An object
no visible statement says exists is invisible, and so are links to it. Its
type and caption are worked out from the visible statements alone, so a
marked source never shows through a shared node's caption.
"""

from __future__ import annotations

import copy
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .model import Dataset, Link, Node
from .names import NameIndex
from .schema import Ontology, SchemaError

SCHEMA_PROP = "$schema"
NAME_PROPS = ("name", "alias", "previous_name")
SAME_AS = "SAME_AS"

TABLES = """
CREATE TABLE IF NOT EXISTS datasets (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    publisher TEXT,
    url TEXT,
    license TEXT,
    reliability TEXT,
    snapshot INTEGER NOT NULL DEFAULT 1,
    last_run_started TEXT,
    last_run_finished TEXT
);
CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY,
    schema TEXT NOT NULL,
    caption TEXT
);
CREATE TABLE IF NOT EXISTS edges (
    id TEXT PRIMARY KEY,
    schema TEXT NOT NULL,
    source_id TEXT NOT NULL,
    target_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS edges_source ON edges (source_id);
CREATE INDEX IF NOT EXISTS edges_target ON edges (target_id);
CREATE TABLE IF NOT EXISTS statements (
    subject_id TEXT NOT NULL,
    prop TEXT NOT NULL,
    value TEXT NOT NULL,
    dataset TEXT NOT NULL REFERENCES datasets (id),
    record_id TEXT,
    confidence REAL NOT NULL DEFAULT 1.0,
    valid_from TEXT,
    valid_to TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    PRIMARY KEY (subject_id, prop, value, dataset)
);
CREATE INDEX IF NOT EXISTS statements_prop ON statements (prop, value);
CREATE TABLE IF NOT EXISTS ingest_runs (
    id INTEGER PRIMARY KEY,
    dataset TEXT NOT NULL REFERENCES datasets (id),
    started TEXT NOT NULL,
    finished TEXT NOT NULL,
    report TEXT NOT NULL
);
-- Review queue for entity resolution (see resolve.py). This is workflow
-- state, not facts: a confirmed match becomes a SAME_AS statement.
CREATE TABLE IF NOT EXISTS match_candidates (
    left_id TEXT NOT NULL,
    right_id TEXT NOT NULL,
    left_dataset TEXT NOT NULL,
    right_dataset TEXT NOT NULL,
    score REAL NOT NULL,
    evidence TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    proposed_at TEXT NOT NULL,
    decided_by TEXT,
    decided_at TEXT,
    PRIMARY KEY (left_id, right_id)
);
-- Who may run which actions (see actions.py). Roles are defined in actions.yaml.
CREATE TABLE IF NOT EXISTS users (
    name TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT
);
-- Audit log: every action submitted, applied or rejected, and every revert.
-- Statements an action writes carry its run id as their record_id.
CREATE TABLE IF NOT EXISTS action_runs (
    id TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    run_by TEXT NOT NULL,
    role TEXT,
    params TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    status TEXT NOT NULL,
    message TEXT,
    edits TEXT,
    reverted_by TEXT,
    reverted_at TEXT
);
CREATE INDEX IF NOT EXISTS action_runs_time ON action_runs (submitted_at);
-- Security (see security.py). Markings a user holds, and markings a dataset
-- carries: a user sees a dataset only if they hold all of its markings.
CREATE TABLE IF NOT EXISTS user_markings (
    user TEXT NOT NULL,
    marking TEXT NOT NULL,
    granted_by TEXT NOT NULL,
    granted_at TEXT NOT NULL,
    PRIMARY KEY (user, marking)
);
CREATE TABLE IF NOT EXISTS dataset_markings (
    dataset TEXT NOT NULL,
    marking TEXT NOT NULL,
    set_by TEXT NOT NULL,
    set_at TEXT NOT NULL,
    PRIMARY KEY (dataset, marking)
);
-- Markings of what each action run wrote (or would have written), so the
-- audit log shows a run only to those who may see its data.
CREATE TABLE IF NOT EXISTS action_run_markings (
    run_id TEXT NOT NULL,
    marking TEXT NOT NULL,
    PRIMARY KEY (run_id, marking)
);
-- Web sign-in: password hashes, sessions (token hashes only) and the security log.
CREATE TABLE IF NOT EXISTS credentials (
    user TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    set_by TEXT NOT NULL,
    set_at TEXT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS security_log (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    event TEXT NOT NULL,
    target TEXT,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS statements_dataset ON statements (dataset, subject_id);
-- Alert rules (see rules.py): watched object sets, run as their owner, and
-- which objects each rule last found, so only new arrivals raise alerts.
CREATE TABLE IF NOT EXISTS rules (
    name TEXT PRIMARY KEY,
    description TEXT,
    owner TEXT NOT NULL,
    definition TEXT NOT NULL,
    min_risk INTEGER,
    severity TEXT NOT NULL DEFAULT 'auto',
    max_alerts INTEGER NOT NULL DEFAULT 50,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_run TEXT,
    last_report TEXT
);
CREATE TABLE IF NOT EXISTS rule_members (
    rule TEXT NOT NULL,
    object_id TEXT NOT NULL,
    entered_at TEXT NOT NULL,
    left_at TEXT,
    alert_id TEXT,
    PRIMARY KEY (rule, object_id)
);
-- Saved object sets (see objectsets.py): named, reusable queries.
CREATE TABLE IF NOT EXISTS object_sets (
    name TEXT PRIMARY KEY,
    description TEXT,
    definition TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

UPSERT_STATEMENT = """
INSERT INTO statements (subject_id, prop, value, dataset, record_id, confidence,
                        valid_from, valid_to, first_seen, last_seen)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (subject_id, prop, value, dataset) DO UPDATE SET
    record_id = excluded.record_id,
    confidence = excluded.confidence,
    valid_from = excluded.valid_from,
    valid_to = excluded.valid_to,
    last_seen = excluded.last_seen
"""

# SQL test for a current statement `s` of dataset `d`.
CURRENT = "(d.snapshot = 0 OR s.last_seen >= d.last_run_started)"
# Dataset ids are written into SQL by restricted views, so they must be plain.
SAFE_DATASET = re.compile(r"^[A-Za-z0-9_.+-]+$")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class Statement:
    prop: str
    value: str
    dataset: str
    record_id: str | None
    confidence: float
    valid_from: str | None
    valid_to: str | None
    first_seen: str
    last_seen: str
    current: bool


class Writer:
    """Writes one ingest run's nodes and links. Get one from Store.ingest()."""

    def __init__(self, store: Store, dataset: str, started: str):
        self.store = store
        self.ontology = store.ontology
        self.db = store.db
        self.dataset = dataset
        self.started = started
        self.counts: Counter[str] = Counter()
        self.problems: Counter[str] = Counter()
        # Anything else the ingestor wants recorded with the run.
        self.extra: dict = {}

    def _statement(self, subject, prop, value, record_id, confidence, valid_from=None, valid_to=None):
        self.db.execute(
            UPSERT_STATEMENT,
            (subject, prop, value, self.dataset, record_id, confidence,
             valid_from, valid_to, self.started, self.started),
        )

    def _problem(self, message: str) -> None:
        self.problems[message] += 1

    def node(self, node: Node, record_id: str | None = None, confidence: float = 1.0) -> bool:
        """Store a node's type and properties. Returns False if it was rejected."""
        try:
            props, problems = self.ontology.check_entity(node.schema, node.props)
        except SchemaError as exc:
            self._problem(f"rejected node: {exc}")
            self.counts["nodes_rejected"] += 1
            return False
        for message in problems:
            self._problem(message)

        row = self.db.execute("SELECT schema, caption FROM entities WHERE id = ?", (node.id,)).fetchone()
        schema, caption = node.schema, None
        if row is not None:
            caption = row["caption"]
            try:
                schema = self.ontology.merge_types(row["schema"], node.schema)
            except SchemaError as exc:
                self._problem(f"type conflict on {node.id}: {exc}; kept {row['schema']}")
                schema = row["schema"]
        if caption is None:
            caption = next(
                (props[p][0] for p in self.ontology.caption_props(node.schema) if p in props),
                node.id,
            )
        self.db.execute(
            "INSERT INTO entities (id, schema, caption) VALUES (?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET schema = excluded.schema, caption = excluded.caption",
            (node.id, schema, caption),
        )
        self._statement(node.id, SCHEMA_PROP, node.schema, record_id, confidence)
        for prop, values in props.items():
            for value in values:
                self._statement(node.id, prop, value, record_id, confidence)
        self.counts["nodes"] += 1
        return True

    def link(self, link: Link, record_id: str | None = None) -> bool:
        """Store a relationship between two stored nodes. Returns False if rejected."""
        schemas = {}
        for end in (link.source, link.target):
            row = self.db.execute("SELECT schema FROM entities WHERE id = ?", (end,)).fetchone()
            if row is None:
                self._problem(f"rejected {link.schema}: no node {end}")
                self.counts["links_rejected"] += 1
                return False
            schemas[end] = row["schema"]
        try:
            props, problems = self.ontology.check_edge(
                link.schema, schemas[link.source], schemas[link.target], link.props
            )
        except SchemaError as exc:
            self._problem(f"rejected link: {exc}")
            self.counts["links_rejected"] += 1
            return False
        for message in problems:
            self._problem(message)

        edge_id, source, target = self.store.edge_key(link.schema, link.source, link.target, link.key)
        self.db.execute(
            "INSERT INTO edges (id, schema, source_id, target_id) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (id) DO NOTHING",
            (edge_id, link.schema, source, target),
        )
        self._statement(edge_id, SCHEMA_PROP, link.schema, record_id, link.confidence,
                        link.valid_from, link.valid_to)
        for prop, values in props.items():
            for value in values:
                self._statement(edge_id, prop, value, record_id, link.confidence)
        self.counts["links"] += 1
        return True

    def value(self, subject_id: str, prop: str, value: object, record_id: str | None = None,
              replace: bool = False, also_in: tuple[str, ...] = ()) -> list[dict]:
        """Write one property value of a stored entity, checked against the ontology.

        With `replace` (always, for single-valued properties), this dataset's
        other values of the property are removed first, and those of the
        datasets in `also_in`. Returns the removed
        statements, so a caller can restore them. Raises SchemaError.
        """
        row = self.db.execute("SELECT schema FROM entities WHERE id = ?", (subject_id,)).fetchone()
        if row is None:
            raise SchemaError(f"no entity {subject_id}")
        spec = self.ontology.properties(row["schema"]).get(prop)
        if spec is None:
            raise SchemaError(f"{row['schema']}: unknown property {prop!r}")
        text = spec.clean(value)
        removed = []
        if replace or not spec.multi:
            for dataset in (self.dataset, *also_in):
                removed += [dict(r) for r in self.db.execute(
                    "SELECT * FROM statements WHERE subject_id = ? AND prop = ? AND dataset = ? "
                    "AND NOT (dataset = ? AND value = ?)", (subject_id, prop, dataset, self.dataset, text))]
                self.db.execute("DELETE FROM statements WHERE subject_id = ? AND prop = ? AND dataset = ? "
                                "AND NOT (dataset = ? AND value = ?)", (subject_id, prop, dataset, self.dataset, text))
        self._statement(subject_id, prop, text, record_id, 1.0)
        return removed

    def report(self) -> dict:
        return {
            "counts": dict(self.counts),
            "problems": dict(self.problems.most_common()),
            **self.extra,
        }


class Store:
    def __init__(self, path: Path | str, ontology: Ontology | None = None, threads: bool = False):
        self.ontology = ontology or Ontology.load()
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # `threads` lets a server hand the connection between threads; it must
        # still use it from one thread at a time.
        self.db = sqlite3.connect(self.path, check_same_thread=not threads)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(TABLES)
        # Shared with restricted views, so a view's transaction joins the store's.
        self._tx = [0]
        # None: every dataset (the engine itself). Otherwise the datasets this
        # view may read, and the markings its user holds.
        self.visible: frozenset[str] | None = None
        self.hidden: frozenset[str] = frozenset()
        self.markings: frozenset[str] | None = None
        self.viewer: str | None = None
        self._mixed: set[str] | None = None

    def restricted(self, datasets, markings=(), viewer: str | None = None) -> Store:
        """A view of the store that reads only these datasets' statements. Writes are unchanged."""
        view = copy.copy(self)
        view.visible = frozenset(datasets)
        for dataset in view.visible:
            if not SAFE_DATASET.match(dataset):
                raise ValueError(f"unsafe dataset id {dataset!r}")
        every = {r["id"] for r in self.db.execute("SELECT id FROM datasets")}
        view.hidden = frozenset(every - view.visible)
        view.markings = frozenset(markings)
        view.viewer = viewer
        view._mixed = None
        return view

    def vis(self, alias: str = "s") -> str:
        """SQL test that statement `alias` is visible in this view."""
        if self.visible is None:
            return "1"
        if not self.visible:
            return "0"
        return f"{alias}.dataset IN ({', '.join(repr(d) for d in sorted(self.visible))})"

    def may_see(self, markings) -> bool:
        """Whether this view's user holds all these markings (the engine itself sees everything)."""
        return self.markings is None or set(markings) <= self.markings

    def sees(self, entity_id: str) -> bool:
        """Whether any visible statement says the object exists."""
        return self.db.execute(
            f"SELECT 1 FROM statements s WHERE s.subject_id = ? AND s.prop = ? AND {self.vis()} LIMIT 1",
            (entity_id, SCHEMA_PROP)).fetchone() is not None

    def mixed(self) -> set[str]:
        """Subjects that hidden datasets also make statements about."""
        if self.visible is None or not self.hidden:
            return set()
        if self._mixed is None:
            self._mixed = {r[0] for r in self.db.execute(
                f"SELECT DISTINCT subject_id FROM statements WHERE dataset IN "
                f"({', '.join('?' * len(self.hidden))})", sorted(self.hidden))}
        return self._mixed

    def labels(self, ids) -> dict[str, tuple[str, str]]:
        """(type, caption) of objects from visible statements only, for objects hidden datasets also describe."""
        ids = [i for i in ids if i in self.mixed()]
        found: dict[str, tuple[str, str]] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            schemas: dict[str, list[str]] = {}
            values: dict[str, dict[str, list[str]]] = {}
            for r in self.db.execute(
                    f"SELECT s.subject_id, s.prop, s.value FROM statements s WHERE s.subject_id IN "
                    f"({', '.join('?' * len(chunk))}) AND {self.vis()} ORDER BY s.first_seen, s.value", chunk):
                if r["prop"] == SCHEMA_PROP:
                    schemas.setdefault(r["subject_id"], []).append(r["value"])
                else:
                    values.setdefault(r["subject_id"], {}).setdefault(r["prop"], []).append(r["value"])
            for entity_id, types in schemas.items():
                schema = types[0]
                for other in types[1:]:
                    try:
                        schema = self.ontology.merge_types(schema, other)
                    except SchemaError:
                        pass
                props = values.get(entity_id, {})
                caption = next((props[p][0] for p in self.ontology.caption_props(schema) if props.get(p)), entity_id)
                found[entity_id] = (schema, caption)
        return found

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """One transaction. Nested calls join the outermost, which commits or rolls back."""
        if self._tx[0]:
            self._tx[0] += 1
            try:
                yield
            finally:
                self._tx[0] -= 1
            return
        self._tx[0] = 1
        try:
            with self.db:
                yield
        finally:
            self._tx[0] = 0

    @contextmanager
    def ingest(self, dataset: Dataset, log_run: bool = True) -> Iterator[Writer]:
        """Run one ingest of a dataset in a single transaction.

        For a snapshot dataset, statements the run does not repeat stop being
        current once it ends. `log_run=False` skips the ingest_runs entry, for
        writers such as actions that keep their own log.
        """
        started = now()
        writer = Writer(self, dataset.id, started)
        with self.transaction():
            self.db.execute(
                "INSERT INTO datasets (id, title, publisher, url, license, reliability, snapshot) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET "
                "title = excluded.title, publisher = excluded.publisher, url = excluded.url, "
                "license = excluded.license, reliability = excluded.reliability, "
                "snapshot = excluded.snapshot",
                (dataset.id, dataset.title, dataset.publisher, dataset.url,
                 dataset.license, dataset.reliability, int(dataset.snapshot)),
            )
            yield writer
            finished = now()
            self.db.execute(
                "UPDATE datasets SET last_run_started = ?, last_run_finished = ? WHERE id = ?",
                (started, finished, dataset.id),
            )
            if log_run:
                self.db.execute(
                    "INSERT INTO ingest_runs (dataset, started, finished, report) VALUES (?, ?, ?, ?)",
                    (dataset.id, started, finished, json.dumps(writer.report())),
                )

    def edge_key(self, schema: str, source: str, target: str, key: str = "") -> tuple[str, str, str]:
        """(edge id, source, target), with the ends of symmetric edges in a fixed order."""
        if self.ontology.relationship(schema).symmetric and source > target:
            source, target = target, source
        return Link(schema, source, target, key=key).edge_id(), source, target

    def retract(self, subject_id: str, dataset: str) -> None:
        """Delete one dataset's statements about an entity or edge.

        For incremental datasets, such as analyst decisions being undone. A
        snapshot dataset would restate them on its next run anyway. Call it
        inside an ingest() block so it shares the transaction.
        """
        self.db.execute("DELETE FROM statements WHERE subject_id = ? AND dataset = ?", (subject_id, dataset))
        if self.db.execute("SELECT 1 FROM statements WHERE subject_id = ? LIMIT 1", (subject_id,)).fetchone():
            return
        self.db.execute("DELETE FROM edges WHERE id = ?", (subject_id,))
        self.db.execute("DELETE FROM entities WHERE id = ?", (subject_id,))

    # --- Reading ------------------------------------------------------------

    def _statements(self, subject_id: str) -> list[Statement]:
        rows = self.db.execute(
            f"SELECT s.*, {CURRENT} AS current FROM statements s "
            f"JOIN datasets d ON d.id = s.dataset WHERE s.subject_id = ? AND {self.vis()} "
            "ORDER BY s.prop, s.confidence DESC, s.value",
            (subject_id,),
        )
        return [
            Statement(
                prop=r["prop"], value=r["value"], dataset=r["dataset"], record_id=r["record_id"],
                confidence=r["confidence"], valid_from=r["valid_from"], valid_to=r["valid_to"],
                first_seen=r["first_seen"], last_seen=r["last_seen"], current=bool(r["current"]),
            )
            for r in rows
        ]

    def entity(self, entity_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM entities WHERE id = ?", (entity_id,)).fetchone()
        if row is None:
            return None
        statements = self._statements(entity_id)
        schema, caption = row["schema"], row["caption"]
        if self.visible is not None:
            if not any(s.prop == SCHEMA_PROP for s in statements):
                return None
            schema, caption = self.labels([entity_id]).get(entity_id, (schema, caption))
        return {
            "id": row["id"],
            "schema": schema,
            "caption": caption,
            "current": any(s.current for s in statements if s.prop == SCHEMA_PROP),
            "statements": statements,
        }

    def links(self, entity_id: str) -> list[dict]:
        """Edges touching an entity, with the other end and their provenance."""
        visible = "" if self.visible is None else (
            f" AND EXISTS (SELECT 1 FROM statements x WHERE x.subject_id = e.id AND x.prop = '{SCHEMA_PROP}' "
            f"AND {self.vis('x')}) AND EXISTS (SELECT 1 FROM statements y WHERE y.subject_id = o.id "
            f"AND y.prop = '{SCHEMA_PROP}' AND {self.vis('y')})")
        rows = self.db.execute(
            "SELECT e.*, o.id AS other_id, o.schema AS other_schema, o.caption AS other_caption "
            "FROM edges e JOIN entities o ON o.id = "
            "CASE WHEN e.source_id = ? THEN e.target_id ELSE e.source_id END "
            f"WHERE (e.source_id = ? OR e.target_id = ?){visible} ORDER BY e.schema, o.caption",
            (entity_id, entity_id, entity_id),
        ).fetchall()
        relabelled = self.labels([r["other_id"] for r in rows]) if self.visible is not None else {}
        links = []
        for r in rows:
            statements = self._statements(r["id"])
            exists = [s for s in statements if s.prop == SCHEMA_PROP]
            props: dict[str, list[str]] = {}
            for s in statements:
                if s.prop != SCHEMA_PROP:
                    props.setdefault(s.prop, []).append(s.value)
            links.append({
                "id": r["id"],
                "schema": r["schema"],
                "direction": "out" if r["source_id"] == entity_id else "in",
                "other_id": r["other_id"],
                "other_schema": relabelled.get(r["other_id"], (r["other_schema"],))[0],
                "other_caption": relabelled.get(r["other_id"], (None, r["other_caption"]))[1],
                "confidence": max((s.confidence for s in exists), default=0.0),
                "valid_from": min((s.valid_from for s in exists if s.valid_from), default=None),
                "valid_to": max((s.valid_to for s in exists if s.valid_to), default=None),
                "datasets": sorted({s.dataset for s in exists}),
                "current": any(s.current for s in exists),
                "props": props,
            })
        return links

    def entities(self) -> Iterator[sqlite3.Row | dict]:
        """All entities, with whether any current statement says they exist."""
        rows = self.db.execute(
            f"SELECT e.id, e.schema, e.caption, MAX({CURRENT}) AS current FROM entities e "
            "JOIN statements s ON s.subject_id = e.id AND s.prop = ? "
            f"JOIN datasets d ON d.id = s.dataset WHERE {self.vis()} GROUP BY e.id",
            (SCHEMA_PROP,),
        )
        if self.visible is None or not self.hidden:
            yield from rows
            return
        rows = rows.fetchall()
        mixed = self.mixed()
        relabelled = self.labels([r["id"] for r in rows if r["id"] in mixed])
        for r in rows:
            row = dict(r)
            if r["id"] in relabelled:
                row["schema"], row["caption"] = relabelled[r["id"]]
            yield row

    def edges(self, schema: str | None = None) -> Iterator[sqlite3.Row]:
        """All edges, or those of one type, with their best confidence and whether they are current.

        `valid_to` is the latest end date the sources give, or None if any gives none.
        """
        yield from self.db.execute(
            f"SELECT e.id, e.schema, e.source_id, e.target_id, MAX(s.confidence) AS confidence, "
            f"MAX({CURRENT}) AS current, "
            "CASE WHEN SUM(s.valid_to IS NULL) > 0 THEN NULL ELSE MAX(s.valid_to) END AS valid_to FROM edges e "
            "JOIN statements s ON s.subject_id = e.id AND s.prop = ? "
            f"JOIN datasets d ON d.id = s.dataset WHERE {self.vis()} "
            + ("AND e.schema = ? " if schema else "") + "GROUP BY e.id",
            (SCHEMA_PROP, schema) if schema else (SCHEMA_PROP,),
        )

    # --- Merged records -----------------------------------------------------

    def same_as_groups(self, include_stale: bool = False) -> dict[str, list[str]]:
        """Records joined by SAME_AS edges: each member's id -> all member ids, sorted.

        A group's first id is its canonical id. Records in no group are left
        out. Unless `include_stale`, only current edges between current records
        count, so a delisted record drops out of its group.
        """
        alive = None if include_stale else {row["id"] for row in self.entities() if row["current"]}
        if alive is None and self.visible is not None:
            alive = {row["id"] for row in self.entities()}
        parent: dict[str, str] = {}

        def root(node: str) -> str:
            while node in parent:
                node = parent[node]
            return node

        for edge in self.edges(SAME_AS):
            a, b = edge["source_id"], edge["target_id"]
            if alive is not None and not ((edge["current"] or include_stale) and a in alive and b in alive):
                continue
            root_a, root_b = root(a), root(b)
            if root_a != root_b:
                # The smaller id becomes the root, so it is also the group's first id.
                parent[max(root_a, root_b)] = min(root_a, root_b)
        groups: dict[str, list[str]] = {}
        for node in set(parent) | set(parent.values()):
            groups.setdefault(root(node), []).append(node)
        return {member: sorted(members) for members in groups.values() for member in members}

    def summary(self, ids: list[str]) -> tuple[str, str]:
        """(type, caption) for records merged together.

        The type is the most specific one they agree on; the caption is the first record's.
        """
        rows = {
            row["id"]: row
            for row in self.db.execute(
                f"SELECT id, schema, caption FROM entities WHERE id IN ({', '.join('?' * len(ids))})", ids)
        }
        rows = {i: {"schema": r["schema"], "caption": r["caption"]} for i, r in rows.items()}
        if self.visible is not None:
            for entity_id, (schema, caption) in self.labels(list(rows)).items():
                rows[entity_id] = {"schema": schema, "caption": caption}
        schema, caption = rows[ids[0]]["schema"], rows[ids[0]]["caption"]
        for other in ids[1:]:
            try:
                schema = self.ontology.merge_types(schema, rows[other]["schema"])
            except (KeyError, SchemaError):
                pass
        return schema, caption

    def merged(self, entity_id: str, groups: dict[str, list[str]] | None = None) -> dict | None:
        """An entity combined with every record SAME_AS joins it to.

        Property values and links from all the records are combined, each with
        the datasets that assert it, so a fact both lists give appears once
        with both as its sources. Links to merged records are combined too.
        `groups` (from same_as_groups, e.g. a Graph's) saves working them out
        again, which reads every entity.
        """
        groups = self.same_as_groups() if groups is None else groups
        ids = groups.get(entity_id, [entity_id])
        members = [e for e in (self.entity(i) for i in ids) if e is not None]
        if not members:
            return None
        schema, caption = self.summary([m["id"] for m in members])

        values: dict[tuple[str, str], dict] = {}
        for member in members:
            for s in member["statements"]:
                if s.prop == SCHEMA_PROP:
                    continue
                value = values.setdefault((s.prop, s.value), {
                    "prop": s.prop, "value": s.value, "datasets": set(), "confidence": 0.0, "current": False,
                })
                value["datasets"].add(s.dataset)
                value["confidence"] = max(value["confidence"], s.confidence)
                value["current"] = value["current"] or s.current

        links: dict[tuple[str, str, str], dict] = {}
        merges = []
        for member in members:
            for link in self.links(member["id"]):
                if link["other_id"] in ids:
                    # Seen from both ends; keep each SAME_AS once.
                    if link["schema"] == SAME_AS and link["direction"] == "out":
                        merges.append({**link, "member": member["id"]})
                    continue
                others = groups.get(link["other_id"], [link["other_id"]])
                key = (link["schema"], link["direction"], others[0])
                if key not in links:
                    other_schema, other_caption = (
                        self.summary(others) if len(others) > 1
                        else (link["other_schema"], link["other_caption"])
                    )
                    links[key] = {
                        "schema": link["schema"], "direction": link["direction"],
                        "other_id": others[0], "other_ids": others,
                        "other_schema": other_schema, "other_caption": other_caption,
                        "datasets": set(), "confidence": 0.0, "current": False,
                        "valid_from": None, "valid_to": link["valid_to"], "props": {},
                    }
                combined = links[key]
                combined["datasets"].update(link["datasets"])
                combined["confidence"] = max(combined["confidence"], link["confidence"])
                combined["current"] = combined["current"] or link["current"]
                if link["valid_from"] and not (combined["valid_from"] and combined["valid_from"] <= link["valid_from"]):
                    combined["valid_from"] = link["valid_from"]
                if combined["valid_to"] and (not link["valid_to"] or link["valid_to"] > combined["valid_to"]):
                    combined["valid_to"] = link["valid_to"]
                for prop, prop_values in link["props"].items():
                    bucket = combined["props"].setdefault(prop, [])
                    bucket.extend(v for v in prop_values if v not in bucket)

        for item in (*values.values(), *links.values()):
            item["datasets"] = sorted(item["datasets"])
        return {
            "id": ids[0],
            "ids": [m["id"] for m in members],
            "schema": schema,
            "caption": caption,
            "current": any(m["current"] for m in members),
            "sources": [(m["id"], s) for m in members for s in m["statements"] if s.prop == SCHEMA_PROP],
            "values": sorted(values.values(), key=lambda v: (v["prop"], v["value"])),
            "links": sorted(links.values(), key=lambda l: (l["schema"], l["other_caption"] or "")),
            "merges": merges,
        }

    def dataset_statements(self, dataset: str, props: tuple[str, ...]) -> Iterator[sqlite3.Row]:
        """(subject_id, prop, value) of a dataset's current statements for some properties."""
        yield from self.db.execute(
            "SELECT s.subject_id, s.prop, s.value FROM statements s JOIN datasets d ON d.id = s.dataset "
            f"WHERE s.dataset = ? AND s.prop IN ({', '.join('?' * len(props))}) AND {CURRENT} AND {self.vis()}",
            (dataset, *props),
        )

    def dataset_edges(self, dataset: str, schemas: tuple[str, ...]) -> Iterator[sqlite3.Row]:
        """(source_id, schema, target_id) of edges a dataset currently asserts."""
        yield from self.db.execute(
            "SELECT DISTINCT e.source_id, e.schema, e.target_id FROM edges e "
            "JOIN statements s ON s.subject_id = e.id AND s.prop = ? "
            "JOIN datasets d ON d.id = s.dataset "
            f"WHERE s.dataset = ? AND e.schema IN ({', '.join('?' * len(schemas))}) AND {CURRENT} AND {self.vis()}",
            (SCHEMA_PROP, dataset, *schemas),
        )

    def name_index(self, current_only: bool = True) -> NameIndex:
        """Index of every entity's names and aliases, for screening."""
        index = NameIndex()
        rows = self.db.execute(
            f"SELECT s.subject_id, s.value FROM statements s JOIN datasets d ON d.id = s.dataset "
            f"WHERE s.prop IN ({', '.join('?' * len(NAME_PROPS))}) AND {self.vis()}"
            + (f" AND {CURRENT}" if current_only else ""),
            NAME_PROPS,
        )
        for row in rows:
            index.add(row["subject_id"], row["value"])
        return index

    def values(self, entity_id: str, prop: str) -> list[str]:
        """Current values of one property of one record."""
        return [
            r["value"] for r in self.db.execute(
                f"SELECT s.value FROM statements s JOIN datasets d ON d.id = s.dataset "
                f"WHERE s.subject_id = ? AND s.prop = ? AND {CURRENT} AND {self.vis()} "
                "ORDER BY s.confidence DESC, s.value",
                (entity_id, prop))
        ]

    def cleanup(self, subject_ids: list[str]) -> None:
        """Drop index rows of entities and edges no statement mentions any more."""
        for subject in subject_ids:
            if not self.db.execute("SELECT 1 FROM statements WHERE subject_id = ? LIMIT 1", (subject,)).fetchone():
                self.db.execute("DELETE FROM edges WHERE id = ?", (subject,))
                self.db.execute("DELETE FROM entities WHERE id = ?", (subject,))

    def counts(self) -> dict:
        def grouped(sql: str) -> dict[str, int]:
            return {r[0]: r[1] for r in self.db.execute(sql)}

        if self.visible is not None:
            entities = list(self.entities())
            seen = {r["id"] for r in entities}
            matches = Counter(r["status"] for r in self.db.execute(
                "SELECT left_id, right_id, status FROM match_candidates")
                if r["left_id"] in seen and r["right_id"] in seen)
            return {
                "entities": dict(Counter(r["schema"] for r in entities).most_common()),
                "edges": dict(Counter(r["schema"] for r in self.edges()).most_common()),
                "statements": self.db.execute(f"SELECT COUNT(*) FROM statements s WHERE {self.vis()}").fetchone()[0],
                "datasets": [dict(r) for r in self.db.execute("SELECT * FROM datasets ORDER BY id")
                             if r["id"] in self.visible],
                "matches": dict(sorted(matches.items())),
            }
        return {
            "entities": grouped("SELECT schema, COUNT(*) FROM entities GROUP BY schema ORDER BY 2 DESC"),
            "edges": grouped("SELECT schema, COUNT(*) FROM edges GROUP BY schema ORDER BY 2 DESC"),
            "statements": self.db.execute("SELECT COUNT(*) FROM statements").fetchone()[0],
            "datasets": [dict(r) for r in self.db.execute("SELECT * FROM datasets ORDER BY id")],
            "matches": grouped("SELECT status, COUNT(*) FROM match_candidates GROUP BY status ORDER BY status"),
        }

    def last_report(self, dataset: str) -> dict | None:
        row = self.db.execute(
            "SELECT report FROM ingest_runs WHERE dataset = ? ORDER BY id DESC LIMIT 1", (dataset,)
        ).fetchone()
        return json.loads(row["report"]) if row else None
