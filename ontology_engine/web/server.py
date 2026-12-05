"""The web app: Object Explorer, object pages, actions, cases, match review, audit log.

A JSON API over the store, plus a single-page front end in static/. Python's
standard library only.

Everyone signs in (security.py): a password checked against its PBKDF2 hash,
then an HttpOnly, SameSite=Strict session cookie. Every request then sees the
store as its user may: datasets with markings they do not hold are left out
of objects, search, the graph, functions, the match queue and the audit log.
Each set of visible datasets gets its own cached graph and name index.

The server listens on this computer only by default, and refuses requests
from other sites (Origin) or other host names (Host). It speaks plain HTTP: to
reach it from other computers, put it behind an HTTPS proxy and start it with
--https, so passwords and cookies are never sent in the clear.
"""

from __future__ import annotations

import json
import mimetypes
import re
import sys
import threading
import traceback
from collections import Counter, OrderedDict
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .. import actions, functions, india, objectsets, patterns, resolve, rules, security
from ..graph import Graph
from ..model import identifier_id, make_id
from ..schema import SchemaError
from ..store import CURRENT, SCHEMA_PROP, Store

STATIC = Path(__file__).with_name("static")
HUB_DEGREE = 300  # above this many links, an object page lists links from the graph, without provenance
LINKS_PER_GROUP = 50
IDENTIFIER_SCHEMAS = {"pan": "PAN", "gstin": "GSTIN", "cin": "CIN", "upi": "UpiId", "email": "Email"}
SEVERITY_ORDER = {"high": 0, "elevated": 1, "medium": 2, "low": 3}
COOKIE = "oe_session"
CACHED_VIEWS = 6  # graphs kept, one per set of visible datasets


class ApiError(Exception):
    def __init__(self, status: int, message: str, problems: list[str] | None = None, run: str | None = None):
        super().__init__(message)
        self.status, self.message, self.problems, self.run = status, message, problems or [], run


class View:
    """One signed-in user's request: the store as they may see it, and caches shared by users who see the same."""

    def __init__(self, app: App, user: str, role: str | None, store: Store):
        self.app, self.user, self.role, self.store = app, user, role, store
        self.markings = sorted(store.markings or ())
        self.cache = app.cache_for(store.visible)
        if "mixed" not in self.cache:
            self.cache["mixed"] = store.mixed()
        store._mixed = self.cache["mixed"]

    def graph(self) -> Graph:
        if self.cache.get("graph") is None:
            self.cache["graph"] = Graph(self.store)
        return self.cache["graph"]

    def index(self):
        if self.cache.get("index") is None:
            self.cache["index"] = self.store.name_index()
        return self.cache["index"]

    def context(self) -> functions.Context:
        return functions.Context(self.store, graph=self.graph, name_index=self.index)

    def at_least(self, role: str) -> bool:
        return self.app.actions.rank(self.role) >= self.app.actions.rank(role)


class App:
    """Shared state: one store connection (used under a lock), and caches that follow the data."""

    def __init__(self, db_path: Path, secure_cookies: bool = False):
        self.store = Store(db_path, threads=True)
        self.actions = actions.Actions.load(self.store.ontology)
        self.lock = threading.Lock()
        self.secure_cookies = secure_cookies
        self._writes = 0
        self._version: tuple | None = None
        self._caches: OrderedDict[frozenset | None, dict] = OrderedDict()
        actions.ensure_users(self.store)

    # --- Caches ---------------------------------------------------------------

    def _fresh(self) -> None:
        # data_version changes when another connection (e.g. the CLI) commits.
        version = (self.store.db.execute("PRAGMA data_version").fetchone()[0], self._writes)
        if version != self._version:
            self._version = version
            self._caches.clear()

    def cache_for(self, visible: frozenset | None) -> dict:
        self._fresh()
        if visible not in self._caches:
            self._caches[visible] = {}
            while len(self._caches) > CACHED_VIEWS:
                self._caches.popitem(last=False)
        self._caches.move_to_end(visible)
        return self._caches[visible]

    def changed(self) -> None:
        self._writes += 1

    def view(self, user: str) -> View:
        return View(self, user, actions.role_of(self.store, user), security.view(self.store, user))

    # --- Reading ----------------------------------------------------------------

    def session(self, v: View | None) -> dict:
        base = {"signed_in": False, "sign_in_ready": security.anyone_can_sign_in(self.store),
                "ontology_version": self.store.ontology.version}
        if v is None:
            return base
        marked = security.dataset_markings(self.store)
        titles = {r["id"]: r["title"] for r in self.store.db.execute("SELECT id, title FROM datasets")}
        return {
            **base, "signed_in": True, "user": v.user, "role": v.role, "roles": self.actions.roles,
            "markings": v.markings,
            "all_markings": [{"name": n, "description": d, "held": n in v.markings}
                             for n, d in self.actions.markings.items()],
            "datasets": {d: {"title": titles.get(d, d), "markings": sorted(marked.get(d, ()))}
                         for d in sorted(v.store.visible or ())},
        }

    def facets(self, v: View) -> dict:
        if v.cache.get("facets") is None:
            g = v.graph()
            kinds = Counter(k for node in g.designations for k in g.kinds(node))
            datasets = {
                r["dataset"]: r["n"] for r in self.store.db.execute(
                    f"SELECT s.dataset, COUNT(DISTINCT s.subject_id) AS n FROM statements s "
                    f"JOIN datasets d ON d.id = s.dataset JOIN entities e ON e.id = s.subject_id "
                    f"WHERE s.prop = ? AND {CURRENT} AND {v.store.vis()} GROUP BY s.dataset", (SCHEMA_PROP,))
            }
            titles = {r["id"]: r["title"] for r in self.store.db.execute("SELECT id, title FROM datasets")}
            marked = security.dataset_markings(self.store)
            v.cache["facets"] = {
                "types": dict(Counter(schema for schema, _ in g.nodes.values()).most_common()),
                "list_kinds": dict(kinds.most_common()),
                "datasets": [{"id": d, "title": titles.get(d, d), "count": n, "markings": sorted(marked.get(d, ()))}
                             for d, n in sorted(datasets.items(), key=lambda x: -x[1])],
                "states": [{"code": s.code, "name": s.name} for s in sorted(india.STATES, key=lambda s: s.name)],
                "patterns": [{"name": name, "title": patterns.PATTERNS[name][0], "count": n}
                             for name, n in patterns.flows(v.store, g).counts().items()],
            }
        return v.cache["facets"]

    def ontology(self, v: View) -> dict:
        o = self.store.ontology
        counts = self.facets(v)["types"]
        return {
            "version": o.version,
            "value_types": o.value_types,
            "types": [
                {"name": e.name, "parent": e.parent, "abstract": e.abstract, "description": e.description,
                 "pass_through": o.pass_through(e.name), "count": counts.get(e.name, 0),
                 "properties": [{"name": p.name, "type": p.type, "multi": p.multi, "required": p.required,
                                 "description": p.description, "values": list(p.values)}
                                for p in e.properties.values()]}
                for e in o.entities.values()
            ],
            "relationships": [
                {"name": r.name, "source": list(r.source), "target": list(r.target), "symmetric": r.symmetric,
                 "description": r.description}
                for r in o.relationships.values()
            ],
            "roles": [{"name": r, "description": self.actions.role_descriptions[r]} for r in self.actions.roles],
            "markings": [{"name": n, "description": d} for n, d in self.actions.markings.items()],
            "actions": [a.describe() for a in self.actions.types.values()],
            "functions": [{"name": f.name, "description": f.description, "applies_to": list(f.applies_to)}
                          for f in functions.REGISTRY.values()],
        }

    def _identifier_hits(self, v: View, query: str) -> list[dict]:
        """Objects for a query that is itself an identifier: the identifier and who holds it."""
        detected = india.detect(query)
        if detected is None:
            return []
        if detected.kind == "aadhaar":
            node_id = make_id("aadhaar", detected.parsed.token)
        elif detected.kind == "phone":
            node_id = identifier_id("Phone", detected.parsed)
        else:
            value = detected.parsed if isinstance(detected.parsed, str) else detected.parsed.value
            schema = IDENTIFIER_SCHEMAS.get(detected.kind)
            if schema is None:
                return []
            node_id = identifier_id(schema, value)
        g = v.graph()
        node = g.canonical(node_id)
        if node not in g.nodes:
            return []
        ctx = v.context()
        hits = [{**ctx.label(node), "kinds": [], "score": 1.0, "via": f"{detected.kind.upper()} match"}]
        verbs = {"DERIVED_FROM": "contains", "HAS_IDENTIFIER": "holds", "HOLDS_ACCOUNT": "holds"}
        for step in g.adjacency.get(node, ()):
            if not step.forward and step.edge in verbs:
                hits.append({**ctx.label(step.node), "kinds": sorted(g.kinds(step.node)), "score": 1.0,
                             "via": f"{verbs[step.edge]} this {detected.kind.upper()}"})
        return hits

    def search(self, v: View, params: dict) -> dict:
        definition: dict = {}
        query = params.get("q", "").strip()
        if query:
            definition["search"] = query
        for key in ("type", "state"):
            if params.get(key):
                definition[key] = params[key]
        for key in ("list_kinds", "datasets", "patterns"):
            if params.get(key):
                definition[key] = [v_ for v_ in params[key].split(",") if v_]
        if params.get("exposed"):
            definition["exposed"] = int(params["exposed"])
        if not definition:
            return {"count": 0, "items": [], "empty": True}
        limit = min(int(params.get("limit", 100)), 500)
        found = objectsets.evaluate(v.context(), definition, limit)
        if query:
            direct = self._identifier_hits(v, query)
            seen = {h["id"] for h in direct}
            found["items"] = direct + [i for i in found["items"] if i["id"] not in seen]
            found["count"] += len(direct)
        return found

    def obj(self, v: View, entity_id: str) -> dict:
        g = v.graph()
        store = v.store
        node = g.canonical(entity_id)
        if node not in g.nodes and store.entity(entity_id) is None:
            raise ApiError(404, f"No object {entity_id}.")
        ontology = store.ontology
        degree = len(g.adjacency.get(node, ()))
        if degree > HUB_DEGREE:
            record = self._hub(v, node)
        else:
            record = store.merged(entity_id, g.groups)
            groups: dict[tuple, list] = {}
            for link in record["links"]:
                groups.setdefault((link["schema"], link["direction"]), []).append(link)
            record["links"] = [l for group in groups.values() for l in group[:LINKS_PER_GROUP]]
            record["link_counts"] = {f"{s}|{d}": len(v_) for (s, d), v_ in groups.items()}
            record["sources"] = [
                {"record": member, "dataset": s.dataset, "record_id": s.record_id,
                 "first_seen": s.first_seen, "last_seen": s.last_seen, "current": s.current}
                for member, s in record["sources"]
            ]
        schema = record["schema"]
        record["type_chain"] = ontology.ancestors(schema)
        record["property_info"] = {
            name: {"type": p.type, "description": p.description}
            for name, p in ontology.properties(schema).items()
        }
        ctx = v.context()
        record["stamps"] = functions.designations(ctx, entity_id) if degree <= HUB_DEGREE else []
        record["kinds"] = sorted(g.kinds(node)) if node in g.nodes else []
        record["functions"] = [{"name": f.name, "description": f.description}
                               for f in functions.applicable(store, schema) if f.name != "designations"]
        record["actions"] = [{"name": a.name, "title": a.title, "param": p, "min_role": a.min_role,
                              "markings": list(a.markings)}
                             for a, p in self.actions.for_object(ontology, schema)]
        record["markings"] = sorted(actions.object_markings(store, entity_id))
        record["degree"] = degree
        return record

    def _hub(self, v: View, node: str) -> dict:
        """An object page for a hub such as a state or a list: properties, and links from the graph."""
        g = v.graph()
        entity = v.store.entity(node)
        values: dict[tuple, dict] = {}
        for s in entity["statements"] if entity else ():
            if s.prop == SCHEMA_PROP:
                continue
            item = values.setdefault((s.prop, s.value), {"prop": s.prop, "value": s.value, "datasets": [],
                                                         "confidence": s.confidence, "current": s.current})
            if s.dataset not in item["datasets"]:
                item["datasets"].append(s.dataset)
        groups: dict[tuple, list] = {}
        for step in g.adjacency.get(node, ()):
            groups.setdefault((step.edge, "out" if step.forward else "in"), []).append(step)
        links = []
        for (schema, direction), steps in groups.items():
            steps.sort(key=lambda s: (not g.kinds(s.node), g.caption(s.node) or ""))
            for step in steps[:LINKS_PER_GROUP]:
                links.append({"schema": schema, "direction": direction, "other_id": step.node,
                              "other_ids": g.members(step.node), "other_schema": g.schema(step.node),
                              "other_caption": g.caption(step.node), "datasets": [], "confidence": step.confidence,
                              "current": True, "valid_from": None, "valid_to": None, "props": {}})
        schema, caption = g.nodes[node]
        return {
            "id": node, "ids": g.members(node), "schema": schema, "caption": caption, "current": True,
            "sources": [], "values": sorted(values.values(), key=lambda v_: (v_["prop"], v_["value"])),
            "links": links, "merges": [], "hub": True,
            "link_counts": {f"{s}|{d}": len(v_) for (s, d), v_ in groups.items()},
        }

    def neighbors(self, v: View, entity_id: str, limit: int = 60) -> dict:
        g = v.graph()
        node = g.canonical(entity_id)
        if node not in g.nodes:
            raise ApiError(404, f"No current object {entity_id}.")
        steps = sorted(g.adjacency.get(node, ()),
                       key=lambda s: (not g.kinds(s.node), not g.ontology.pass_through(g.schema(s.node)), s.edge))
        chosen: dict[str, dict] = {}
        edges = []
        for step in steps:
            if step.node not in chosen:
                if len(chosen) >= limit:
                    continue
                chosen[step.node] = {"id": step.node, "caption": g.caption(step.node), "schema": g.schema(step.node),
                                     "listed": bool(g.kinds(step.node))}
            edges.append({"source": node if step.forward else step.node, "target": step.node if step.forward else node,
                          "edge": step.edge, "confidence": step.confidence})
        for other in list(chosen):
            for step in g.adjacency.get(other, ()):
                if step.forward and step.node in chosen and step.node != other:
                    edges.append({"source": other, "target": step.node, "edge": step.edge,
                                  "confidence": step.confidence})
        centre = {"id": node, "caption": g.caption(node), "schema": g.schema(node), "listed": bool(g.kinds(node)),
                  "centre": True}
        return {"nodes": [centre, *chosen.values()], "edges": edges,
                "total": len({s.node for s in g.adjacency.get(node, ())})}

    def cases(self, v: View) -> list[dict]:
        found = objectsets.evaluate(v.context(), {"type": "Case"}, None)["items"]
        g = v.graph()
        for case in found:
            values = {}
            for prop in ("status", "priority", "agency", "opened_date", "opened_by"):
                got = v.store.values(case["id"], prop)
                values[prop] = got[0] if got else None
            case.update(values)
            case["subjects"] = sum(1 for s in g.adjacency.get(case["id"], ()) if s.edge == "CASE_SUBJECT")
        order = {"open": 0, "investigating": 1, "referred": 2, "closed": 3}
        return sorted(found, key=lambda c: (order.get(c["status"], 9), c["opened_date"] or ""), reverse=False)

    def matches(self, v: View, status: str, limit: int) -> list[dict]:
        rows = resolve.candidates(v.store, None if status == "all" else status, 0.0, limit)
        labels: dict[str, dict] = {}

        def label(entity_id: str) -> dict:
            if entity_id not in labels:
                entity = v.store.entity(entity_id)
                labels[entity_id] = {"id": entity_id, "caption": entity["caption"] if entity else entity_id,
                                     "schema": entity["schema"] if entity else "?"}
            return labels[entity_id]

        return [{**row, "left": label(row["left_id"]), "right": label(row["right_id"])} for row in rows]

    def path(self, v: View, a: str, b: str) -> dict:
        g = v.graph()
        hit = g.path(a, b, 6)
        if hit is None:
            return {"found": False}
        ctx = v.context()
        return {"found": True, "confidence": hit.confidence, "start": ctx.label(g.canonical(a)),
                "steps": [{**ctx.label(s.node), "edge": s.edge, "forward": s.forward, "confidence": s.confidence}
                          for s in hit.path]}

    def alerts(self, v: View, status: str, limit: int = 300) -> list[dict]:
        """Alerts the user can see, most severe and riskiest first."""
        definition: dict = {"type": "Alert"}
        if status != "all":
            definition["props"] = {"status": status}
        found = []
        for item in objectsets.evaluate(v.context(), definition, None)["items"]:
            values = {p: v.store.values(item["id"], p)
                      for p in ("severity", "rule", "reason", "risk_score", "raised_date", "raised_by", "status",
                                "decided_by", "decision_note")}
            subject = next((l for l in v.store.links(item["id"]) if l["schema"] == "ALERT_ON"), None)
            found.append({
                "id": item["id"], "caption": item["caption"],
                **{k: (vals[0] if vals else None) for k, vals in values.items() if k != "reason"},
                "reasons": values["reason"],
                "subject": {"id": subject["other_id"], "caption": subject["other_caption"],
                            "schema": subject["other_schema"]} if subject else None,
                "markings": sorted(actions.object_markings(v.store, item["id"])),
            })
        found.sort(key=lambda a: (SEVERITY_ORDER.get(a["severity"], 9), -float(a["risk_score"] or 0),
                                  a["raised_date"] or ""))
        return found[:limit]

    def rule_list(self, v: View) -> list[dict]:
        """Every rule; the counts of a rule's last run only for those who see at least what its owner sees."""
        held = security.all_user_markings(self.store)
        open_alerts = Counter(a["rule"] for a in self.alerts(v, "open", 100_000))
        found = []
        for rule in rules.all_rules(self.store):
            item = {k: val for k, val in rule.describe().items() if k != "last_report"}
            sees_as_much = v.user == rule.owner or held.get(rule.owner, set()) <= set(v.markings)
            last = rule.last_report or {}
            item["last"] = ({k: last.get(k) for k in ("status", "reason", "members", "entered", "left", "alerts",
                                                       "held_back")} if sees_as_much else
                            {"status": last.get("status"), "hidden": True})
            item["open_alerts"] = open_alerts.get(rule.name, 0)
            item["may_manage"] = v.user == rule.owner or v.at_least(rules.MANAGER)
            found.append(item)
        return found

    def save_rule(self, v: View, body: dict) -> dict:
        try:
            baseline = rules.save(
                self.store, self.actions, v.user, str(body.get("name", "")), body.get("definition") or {},
                str(body.get("description", "")),
                None if body.get("min_risk") in (None, "") else int(body["min_risk"]),
                str(body.get("severity") or "auto"), int(body.get("max_alerts") or rules.DEFAULT_MAX_ALERTS),
                bool(body.get("from_now")))
        except (rules.RuleError, ValueError) as exc:
            raise ApiError(400, str(exc)) from None
        finally:
            self.changed()
        return {"saved": str(body.get("name", "")).strip(),
                "baseline": baseline and {k: baseline[k] for k in ("members", "entered")}}

    def run_rule(self, v: View, name: str, dry_run: bool) -> dict:
        rule = rules.get(self.store, name)
        if rule is None:
            raise ApiError(404, f"No rule {name}.")
        if v.user != rule.owner and not v.at_least(rules.MANAGER):
            raise ApiError(403, f"Only {rule.owner}, who owns the rule, or a {rules.MANAGER} may run it.")
        try:
            report = rules.run(self.store, self.actions, name, dry_run=dry_run)
        finally:
            self.changed()
        counts = {k: report.get(k) for k in ("rule", "status", "reason", "members", "entered", "left", "held_back")}
        counts["alerts"] = len(report["alerts"]) if not dry_run else len(report.get("would_alert", []))
        counts["errors"] = len(report["errors"])
        counts["dry_run"] = dry_run
        if v.user == rule.owner and dry_run:
            counts["would_alert"] = report.get("would_alert", [])
        return counts

    def run_all_rules(self, v: View) -> dict:
        if not v.at_least(rules.MANAGER):
            raise ApiError(403, f"Running every rule needs the {rules.MANAGER} role.")
        try:
            reports = rules.run_all(self.store, self.actions)
        finally:
            self.changed()
        return {"message": rules.summary(reports) or "No enabled rules.", "rules": len(reports)}

    def change_rule(self, v: View, name: str, change: str) -> dict:
        try:
            if change == "delete":
                rules.delete(self.store, self.actions, v.user, name)
            else:
                rules.set_enabled(self.store, self.actions, v.user, name, change == "enable")
        except rules.RuleError as exc:
            raise ApiError(400, str(exc)) from None
        finally:
            self.changed()
        return {"rule": name, "done": change}

    # --- Writing ------------------------------------------------------------------

    def run_action(self, v: View, name: str, params: dict, markings: list) -> dict:
        try:
            result = actions.run(self.store, self.actions, name, params, v.user, graph=v.graph, markings=markings)
        except actions.ActionError as exc:
            raise ApiError(400, exc.args[0], exc.problems, exc.run_id) from None
        finally:
            self.changed()
        return result

    def revert(self, v: View, run_id: str) -> dict:
        try:
            return actions.revert(self.store, self.actions, run_id, v.user)
        except actions.ActionError as exc:
            raise ApiError(400, str(exc)) from None
        finally:
            self.changed()

    def save_set(self, v: View, body: dict) -> dict:
        if not v.at_least("analyst"):
            raise ApiError(403, "Saving object sets needs the analyst role.")
        name = str(body.get("name", "")).strip()
        if not re.match(r"^[\w .,'()-]{1,80}$", name):
            raise ApiError(400, "Give the set a name of up to 80 letters, digits and spaces.")
        try:
            objectsets.save(self.store, name, body.get("definition") or {}, v.user, str(body.get("description", "")))
        except (ValueError, SchemaError) as exc:
            raise ApiError(400, str(exc)) from None
        return {"saved": name}


class Handler(BaseHTTPRequestHandler):
    app: App
    allowed_hosts: set[str]
    server_version = "OntologyEngine/0.3"

    def log_message(self, fmt: str, *args) -> None:  # quieter than the default
        if not str(args[0]).startswith("GET /static"):
            sys.stderr.write("%s  %s\n" % (self.log_date_time_string(), fmt % args))

    # --- Plumbing -------------------------------------------------------------------

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.send_header("Cache-Control", "no-store")
        for name, value in getattr(self, "_out", ()):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _guard(self) -> None:
        host = (self.headers.get("Host") or "").lower()
        if host not in self.allowed_hosts:
            raise ApiError(403, "Unknown host name.")
        origin = self.headers.get("Origin")
        if origin and re.sub(r"^https?://", "", origin.lower()) not in self.allowed_hosts:
            raise ApiError(403, "Requests from other sites are refused.")

    def _body(self) -> dict:
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            raise ApiError(415, "Send JSON.")
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            raise ApiError(413, "Request too large.")
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            raise ApiError(400, "The request body is not valid JSON.") from None
        if not isinstance(body, dict):
            raise ApiError(400, "Send a JSON object.")
        return body

    def _token(self) -> str | None:
        try:
            cookie = SimpleCookie(self.headers.get("Cookie") or "")
        except CookieError:
            return None
        morsel = cookie.get(COOKIE)
        return morsel.value if morsel else None

    def _set_cookie(self, token: str, max_age: int) -> None:
        secure = "; Secure" if self.app.secure_cookies else ""
        self._out.append(("Set-Cookie", f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; "
                                        f"Max-Age={max_age}{secure}"))

    def _dispatch(self, method: str) -> None:
        self._out: list[tuple[str, str]] = []
        try:
            self._guard()
            url = urlparse(self.path)
            parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
            params = {k: v[-1] for k, v in parse_qs(url.query).items()}
            if method == "GET" and (not parts or parts[0] == "static"):
                return self._static(parts)
            if not parts or parts[0] != "api":
                raise ApiError(404, "Not found.")
            body = self._body() if method == "POST" else {}
            with self.app.lock:
                data = self._api(method, parts[1:], params, body)
            self._json(200, data)
        except ApiError as exc:
            self._json(exc.status, {"error": exc.message, "problems": exc.problems, "run": exc.run})
        except (functions.FunctionError, ValueError, SchemaError) as exc:
            self._json(400, {"error": str(exc), "problems": []})
        except Exception:  # noqa: BLE001 - report, keep serving
            traceback.print_exc()
            self._json(500, {"error": "Something went wrong on the server; its console has the details.",
                             "problems": []})

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_HEAD(self) -> None:  # noqa: N802 - health checks
        self.send_response(200 if urlparse(self.path).path in ("/", "/static/index.html") else 404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def _static(self, parts: list[str]) -> None:
        name = "index.html" if not parts else "/".join(parts[1:])
        path = (STATIC / name).resolve()
        if STATIC.resolve() not in path.parents or not path.is_file():
            raise ApiError(404, "Not found.")
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type.endswith("javascript"):
            content_type += "; charset=utf-8"
        self._send(200, path.read_bytes(), content_type)

    # --- Routes -----------------------------------------------------------------------

    def _api(self, method: str, parts: list[str], params: dict, body: dict):
        app = self.app
        route = parts[0] if parts else ""
        rest = parts[1:]

        if route == "login" and method == "POST":
            try:
                token = security.sign_in(app.store, str(body.get("name", "")), str(body.get("password", "")),
                                         where=f"from {self.client_address[0]}")
            except security.SecurityError as exc:
                raise ApiError(401, str(exc)) from None
            self._set_cookie(token, int(security.LIFETIME.total_seconds()))
            return app.session(app.view(security.session_user(app.store, token)))
        if route == "logout" and method == "POST":
            security.sign_out(app.store, self._token())
            self._set_cookie("", 0)
            return app.session(None)

        user = security.session_user(app.store, self._token())
        if route == "session" and method == "GET":
            return app.session(app.view(user) if user else None)
        if user is None:
            raise ApiError(401, "Sign in first.")
        v = app.view(user)

        if method == "GET":
            if route == "facets":
                return app.facets(v)
            if route == "ontology":
                return app.ontology(v)
            if route == "search":
                return app.search(v, params)
            if route == "object" and rest:
                if len(rest) > 1 and rest[1] == "neighbors":
                    return app.neighbors(v, rest[0], min(int(params.get("limit", 60)), 150))
                return app.obj(v, rest[0])
            if route == "fn" and len(rest) == 2:
                options = {k: val for k, val in params.items()}
                return functions.call(v.context(), rest[0], rest[1], **options)
            if route == "cases":
                return app.cases(v)
            if route == "matches":
                return app.matches(v, params.get("status", "pending"), min(int(params.get("limit", 100)), 500))
            if route == "audit":
                return actions.log(v.store, min(int(params.get("limit", 100)), 1000),
                                   params.get("user") or None, params.get("action") or None)
            if route == "sets":
                if rest:
                    saved = objectsets.get(app.store, rest[0])
                    if saved is None:
                        raise ApiError(404, f"No object set {rest[0]}.")
                    return {**saved, **objectsets.evaluate(v.context(), saved["definition"],
                                                           min(int(params.get("limit", 200)), 1000))}
                return objectsets.all_sets(app.store)
            if route == "path":
                return app.path(v, params.get("from", ""), params.get("to", ""))
            if route == "alerts":
                status = params.get("status", "open")
                if status not in ("open", "dismissed", "escalated", "all"):
                    raise ApiError(400, "status is open, dismissed, escalated or all.")
                return app.alerts(v, status)
            if route == "rules":
                return app.rule_list(v)
        if method == "POST":
            if route == "actions" and len(rest) == 1:
                markings = body.get("markings") or []
                if not isinstance(markings, list):
                    raise ApiError(400, "markings: a list of marking names.")
                return app.run_action(v, rest[0], body.get("params") or {}, markings)
            if route == "audit" and len(rest) == 2 and rest[1] == "revert":
                return app.revert(v, rest[0])
            if route == "sets":
                return app.save_set(v, body)
            if route == "rules" and not rest:
                return app.save_rule(v, body)
            if route == "rules" and len(rest) == 2 and rest[1] == "run":
                return app.run_rule(v, rest[0], bool(body.get("dry_run")))
            if route == "rules" and len(rest) == 2 and rest[1] in ("enable", "disable"):
                return app.change_rule(v, rest[0], rest[1])
            if route == "run-rules":
                return app.run_all_rules(v)
        if method == "DELETE" and route == "rules" and len(rest) == 1:
            return app.change_rule(v, rest[0], "delete")
        if method == "DELETE" and route == "sets" and rest:
            if not v.at_least("analyst"):
                raise ApiError(403, "Deleting object sets needs the analyst role.")
            return {"deleted": objectsets.delete(app.store, rest[0])}
        raise ApiError(404, "Not found.")


LOCAL = ("127.0.0.1", "localhost", "::1")


def make_server(db_path: Path, host: str = "127.0.0.1", port: int = 8765,
                secure_cookies: bool = False) -> tuple[ThreadingHTTPServer, App]:
    """A server for the app, not yet serving. Port 0 picks a free port."""
    app = App(db_path, secure_cookies)
    server = ThreadingHTTPServer((host, port), Handler)
    port = server.server_address[1]
    names = {host, "localhost", "127.0.0.1", "[::1]"} if host in LOCAL else {host}
    server.RequestHandlerClass = type("BoundHandler", (Handler,), {
        "app": app, "allowed_hosts": {f"{n}:{port}" for n in names}})
    return server, app


def serve(db_path: Path, host: str = "127.0.0.1", port: int = 8765, secure_cookies: bool = False) -> None:
    server, app = make_server(db_path, host, port, secure_cookies)
    if host not in LOCAL and not secure_cookies:
        print("Warning: listening beyond this computer over plain HTTP. Passwords and session cookies would cross "
              "the network unencrypted: put an HTTPS proxy in front and start with --https.")
    print(f"Ontology engine: http://{'localhost' if host == '127.0.0.1' else host}:{port}/  (Ctrl+C to stop)")
    if not security.anyone_can_sign_in(app.store):
        print("No one can sign in yet. Set a password first:  py -m ontology_engine passwd NAME")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.store.close()
