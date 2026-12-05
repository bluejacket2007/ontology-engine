"""Lineage: which run, file and row every fact came from.

Each statement keeps its dataset, its record id (a source's row or entry id,
or the action run that wrote it) and when it was first and last asserted.
Ingest runs log their start time, which is the last_seen of every statement
they assert, so a fact leads back to the run that last stated it, and through
the run's report to the file (with its SHA-256), the mapping and who loaded it.
Facts that analysts wrote lead to the action run in the audit log instead.
"""

from __future__ import annotations

import json

from .actions import is_analyst
from .store import SCHEMA_PROP, Store


def runs(store: Store, dataset: str | None = None, limit: int = 20) -> list[dict]:
    """Ingest runs of datasets the store's viewer can see, newest first: applied ones and, for mapped files, failed ones."""
    sql, args = "SELECT * FROM ingest_runs", []
    if dataset:
        sql += " WHERE dataset = ?"
        args.append(dataset)
    sql += " ORDER BY id DESC"
    found = []
    for row in store.db.execute(sql, args):
        if len(found) >= limit:
            break
        if store.visible is not None and row["dataset"] not in store.visible:
            continue
        report = json.loads(row["report"])
        found.append({
            "run": row["id"], "dataset": row["dataset"], "started": row["started"], "finished": row["finished"],
            "status": report.get("status", "applied"), "run_by": report.get("run_by"),
            "source": report.get("source"), "mapping": report.get("mapping"), "rows": report.get("rows"),
            "counts": report.get("counts", {}), "failed": report.get("failed", []),
        })
    return found


class _Runs:
    """Looks up the run behind a statement, with a cache."""

    def __init__(self, store: Store):
        self.store = store
        self._ingest: dict[tuple[str, str], dict | None] = {}
        self._actions: dict[str, dict | None] = {}

    def ingest(self, dataset: str, started: str) -> dict | None:
        key = (dataset, started)
        if key not in self._ingest:
            row = self.store.db.execute(
                "SELECT id, report FROM ingest_runs WHERE dataset = ? AND started = ?", key).fetchone()
            if row is None:
                self._ingest[key] = None
            else:
                report = json.loads(row["report"])
                self._ingest[key] = {
                    "kind": "ingest", "run": row["id"], "started": started, "run_by": report.get("run_by"),
                    "file": (report.get("source") or {}).get("name"),
                    "sha256": (report.get("source") or {}).get("sha256"),
                    "mapping": (report.get("mapping") or {}).get("name"),
                }
        return self._ingest[key]

    def action(self, run_id: str) -> dict | None:
        if run_id not in self._actions:
            row = self.store.db.execute(
                "SELECT id, action, run_by, submitted_at, status FROM action_runs WHERE id = ?", (run_id,)).fetchone()
            self._actions[run_id] = None if row is None else {
                "kind": "action", "run": row["id"], "action": row["action"], "run_by": row["run_by"],
                "started": row["submitted_at"], "status": row["status"],
            }
        return self._actions[run_id]


def trace(store: Store, entity_id: str) -> dict | None:
    """Every statement about an entity and its links, each with the run that last asserted it.

    Returns {"id", "schema", "caption", "facts": [...], "links": [...]}, or None
    if there is no such entity. Each fact has prop, value, dataset, record_id,
    current, first_seen, last_seen and `run`: the ingest run (with its file,
    SHA-256 and mapping) or the action run, when it can be found.
    """
    entity = store.entity(entity_id)
    if entity is None:
        return None
    lookup = _Runs(store)

    def describe(subject_id: str) -> list[dict]:
        rows = store.db.execute(
            "SELECT s.* FROM statements s "
            f"WHERE s.subject_id = ? AND {store.vis()} ORDER BY s.prop, s.dataset, s.value", (subject_id,))
        found = []
        for s in rows:
            if is_analyst(s["dataset"]) and s["record_id"]:
                run = lookup.action(s["record_id"])
            else:
                run = lookup.ingest(s["dataset"], s["last_seen"])
            found.append({
                "prop": s["prop"], "value": s["value"], "dataset": s["dataset"], "record_id": s["record_id"],
                "confidence": s["confidence"], "first_seen": s["first_seen"], "last_seen": s["last_seen"],
                "run": run,
            })
        return found

    facts = describe(entity_id)
    for fact in facts:
        fact["current"] = any(s.current for s in entity["statements"]
                              if s.prop == fact["prop"] and s.value == fact["value"] and s.dataset == fact["dataset"])
    links = []
    for link in store.links(entity_id):
        for fact in describe(link["id"]):
            if fact["prop"] == SCHEMA_PROP:
                links.append({**fact, "schema": link["schema"], "direction": link["direction"],
                              "other_id": link["other_id"], "other_caption": link["other_caption"],
                              "current": link["current"]})
    return {"id": entity["id"], "schema": entity["schema"], "caption": entity["caption"],
            "current": entity["current"], "facts": facts, "links": links}
