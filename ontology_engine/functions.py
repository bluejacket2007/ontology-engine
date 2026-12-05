"""Functions: logic that runs on objects, for the CLI, the web app and action rules.

Each function takes an object (and sometimes options) and returns plain
data. Functions say which object types they apply to, so the web app shows
them on those objects' pages, and actions use them as submission criteria
(see actions.yaml).

Scores here are for prioritizing an analyst's attention. Every point comes
with the reason for it, and none of them decides anything by itself.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from . import india, patterns
from .graph import DESIGNATION, Graph
from .names import NameIndex, tokens
from .store import Store

# How much a listing weighs, by kind of list (0-100).
LIST_WEIGHTS = {
    "sanctions": 100,
    "terrorist_designation": 100,
    "unlawful_association": 85,
    "wanted": 85,
    "debarment": 55,
    "regulatory_warning": 25,
}
LAPSED_FACTOR = 0.25  # a listing that has ended
HOP_DECAY = {1: 0.6, 2: 0.35, 3: 0.15}  # exposure through 1, 2 or 3 links
PEP_POINTS, RCA_POINTS = 20, 10
STR_POINTS, STR_MAX = 10, 30
PATTERN_MAX = 30  # transaction patterns, each worth its points in patterns.PATTERNS
ANOMALY_POINTS, ANOMALY_MAX = 10, 20
BANDS = ((80, "high"), (50, "elevated"), (20, "medium"), (0, "low"))
IDENTIFIER_LINKS = ("HAS_IDENTIFIER", "HOLDS_ACCOUNT", "CONTROLS_WALLET")


class FunctionError(ValueError):
    """A function was called with an object it cannot run on."""


class Context:
    """What a function can read: the store, and the graph and name index built from it on first use.

    A long-running server passes factories that return cached copies.
    """

    def __init__(self, store: Store, graph: Callable[[], Graph] | None = None,
                 name_index: Callable[[], NameIndex] | None = None):
        self.store = store
        self._graph_factory = graph or (lambda: Graph(store))
        self._index_factory = name_index or store.name_index
        self._graph: Graph | None = None
        self._index: NameIndex | None = None
        self._programs: dict[str, dict] = {}

    @property
    def graph(self) -> Graph:
        if self._graph is None:
            self._graph = self._graph_factory()
        return self._graph

    @property
    def flows(self) -> patterns.Flows:
        """Visible transfers by party, with their patterns (patterns.py), built once per graph."""
        return patterns.flows(self.store, self.graph)

    @property
    def name_index(self) -> NameIndex:
        if self._index is None:
            self._index = self._index_factory()
        return self._index

    def node(self, entity_id: str) -> str:
        """The canonical graph node for a record, or FunctionError if it is not current."""
        node = self.graph.canonical(entity_id)
        if node not in self.graph.nodes:
            raise FunctionError(f"no current object {entity_id!r}")
        return node

    def program(self, program_id: str) -> dict:
        if program_id not in self._programs:
            entity = self.store.entity(program_id)
            values = {}
            for s in entity["statements"] if entity else ():
                values.setdefault(s.prop, s.value)
            self._programs[program_id] = {
                "id": program_id,
                "name": entity["caption"] if entity else program_id,
                "authority": values.get("authority", ""),
                "list_kind": values.get("list_kind", "sanctions"),
            }
        return self._programs[program_id]

    def label(self, node_id: str) -> dict:
        schema, caption = self.graph.nodes[node_id]
        return {"id": node_id, "ids": self.graph.members(node_id), "caption": caption, "schema": schema}


@dataclass(frozen=True)
class Function:
    name: str
    description: str
    run: Callable
    applies_to: tuple[str, ...] = ()  # object types whose pages show it
    params: dict[str, dict] = field(default_factory=dict)  # options beyond the object


REGISTRY: dict[str, Function] = {}


def function(name: str, description: str, applies_to: tuple[str, ...] = (), **params: dict):
    def register(run: Callable) -> Callable:
        REGISTRY[name] = Function(name, description, run, applies_to, params)
        return run
    return register


def call(ctx: Context, name: str, entity_id: str, **options):
    if name not in REGISTRY:
        raise FunctionError(f"unknown function {name!r}")
    fn = REGISTRY[name]
    for option, value in list(options.items()):
        spec = fn.params.get(option)
        if spec is None:
            raise FunctionError(f"{name}: unknown option {option!r}")
        if spec.get("type") == "number":
            options[option] = int(value)
    return fn.run(ctx, entity_id, **options)


def applicable(store: Store, schema: str) -> list[Function]:
    return [f for f in REGISTRY.values() if any(store.ontology.is_a(schema, t) for t in f.applies_to)]


def _today() -> str:
    return date.today().isoformat()


# --- Lists --------------------------------------------------------------------

@function("designations", "Sanctions, terrorist designations, wanted notices and debarments the object is on, "
          "across all merged records.", applies_to=("Thing",))
def designations(ctx: Context, entity_id: str) -> list[dict]:
    record = ctx.store.merged(entity_id, ctx.graph.groups)
    if record is None:
        raise FunctionError(f"no object {entity_id!r}")
    found = []
    for link in record["links"]:
        if link["schema"] != DESIGNATION or link["direction"] != "out":
            continue
        program = ctx.program(link["other_id"])
        found.append({
            **program,
            "since": link["valid_from"],
            "until": link["valid_to"],
            "active": link["current"] and not (link["valid_to"] and link["valid_to"] < _today()),
            "datasets": link["datasets"],
            "notes": link["props"].get("notes", []),
        })
    return sorted(found, key=lambda d: (not d["active"], -LIST_WEIGHTS.get(d["list_kind"], 0), d["name"]))


@function("exposure", "Listed objects within a few links, nearest and most certain first, with the path to each.",
          applies_to=("Thing",), hops={"type": "number", "default": 3}, limit={"type": "number", "default": 15})
def exposure(ctx: Context, entity_id: str, hops: int = 3, limit: int = 15) -> list[dict]:
    g = ctx.graph
    start = ctx.node(entity_id)
    found = []
    for hit in g.exposure(start, hops)[:limit]:
        found.append({
            **ctx.label(hit.node),
            "distance": hit.distance,
            "confidence": round(hit.confidence, 3),
            "kinds": sorted(g.kinds(hit.node)),
            "programs": sorted(g.caption(p) for p in g.designations[hit.node]),
            "path": [
                {**ctx.label(step.node), "edge": step.edge, "forward": step.forward,
                 "confidence": step.confidence}
                for step in hit.path
            ],
        })
    return found


# --- Politically exposed persons ------------------------------------------------

@function("pep_status", "Public offices held, and close relatives who hold them (PEP and RCA status).",
          applies_to=("Person",))
def pep_status(ctx: Context, entity_id: str) -> dict:
    g = ctx.graph
    start = ctx.node(entity_id)
    record = ctx.store.merged(entity_id, ctx.graph.groups)
    # Each term of office separately: the merged view would fold them into one link.
    positions = [
        {"position": link["other_caption"], "id": link["other_id"], "from": link["valid_from"],
         "to": link["valid_to"], "status": ", ".join(link["props"].get("status", []))}
        for member in record["ids"] for link in ctx.store.links(member)
        if link["schema"] == "HOLDS_POSITION" and link["current"]
    ]
    relatives = []
    for step in g.adjacency.get(start, ()):
        if step.edge != "FAMILY_OF":
            continue
        offices = sorted({g.caption(s.node) for s in g.adjacency.get(step.node, ()) if s.edge == "HOLDS_POSITION"})
        if offices:
            relatives.append({**ctx.label(step.node), "positions": offices})
    classes = {v["value"] for v in record["values"] if v["prop"] == "classification"}
    pep = bool(positions) or "politically exposed person" in classes
    return {
        "pep": pep,
        "rca": not pep and (bool(relatives) or any(c.startswith("relative or close associate") for c in classes)),
        "positions": sorted(positions, key=lambda p: p["from"] or "", reverse=True),
        "pep_relatives": relatives,
    }


# --- Indian identifiers ---------------------------------------------------------

def _holders(g: Graph, identifier: str, edge: str, start: str) -> list[str]:
    return sorted({s.node for s in g.adjacency.get(identifier, ())
                   if s.edge == edge and not s.forward and s.node != start})


@function("shared_identifiers", "Other records that use the same PAN, GSTIN, phone, email, UPI ID, account, "
          "document or street address.", applies_to=("Agent",))
def shared_identifiers(ctx: Context, entity_id: str) -> list[dict]:
    g = ctx.graph
    start = ctx.node(entity_id)
    found = []
    for step in g.adjacency.get(start, ()):
        if not step.forward:
            continue
        if step.edge not in IDENTIFIER_LINKS and not (step.edge == "HAS_ADDRESS" and g.schema(step.node) == "Address"):
            continue
        others = _holders(g, step.node, step.edge, start)
        if others:
            found.append({
                **ctx.label(step.node),
                "via": step.edge,
                "others": [{**ctx.label(o), "kinds": sorted(g.kinds(o))} for o in others[:25]],
                "count": len(others),
            })
    return sorted(found, key=lambda f: (-f["count"], f["schema"]))


def _compatible(store: Store, schema: str, expected: str) -> bool:
    return store.ontology.is_a(schema, expected) or store.ontology.is_a(expected, schema)


@function("identifier_checks", "Checks on Indian identifiers: PAN holder type and initial against the record, "
          "more than one PAN, PANs shared with other records, section 8 companies.", applies_to=("Agent",))
def identifier_checks(ctx: Context, entity_id: str) -> list[dict]:
    g = ctx.graph
    start = ctx.node(entity_id)
    schema = g.schema(start)
    record = ctx.store.merged(entity_id, ctx.graph.groups)
    names = [v["value"] for v in record["values"] if v["prop"] in ("name", "alias")]
    initials = {t[0].upper() for name in names for t in tokens(name) if t}
    findings = []

    def add(severity: str, check: str, message: str) -> None:
        findings.append({"severity": severity, "check": check, "message": message})

    pans = []
    for step in g.adjacency.get(start, ()):
        if not step.forward or step.edge != "HAS_IDENTIFIER":
            continue
        kind, value = g.schema(step.node), g.caption(step.node)
        if kind == "PAN":
            try:
                pan = india.parse_pan(value)
            except ValueError:
                continue
            pans.append(pan)
            if pan.entity_type and not _compatible(ctx.store, schema, pan.entity_type):
                add("warning", "PAN holder type",
                    f"PAN {pan.value} belongs to a {pan.holder_type} (4th letter {pan.holder_code}), "
                    f"but this record is a {schema}.")
            if initials and pan.name_initial not in initials:
                add("info", "PAN initial",
                    f"PAN {pan.value}: its 5th letter {pan.name_initial} is not the initial of any name on "
                    "this record. For individuals it is the surname's initial, so spellings can differ.")
            others = _holders(g, step.node, "HAS_IDENTIFIER", start)
            if others:
                listed = [o for o in others if g.kinds(o)]
                add("warning", "PAN shared",
                    f"PAN {pan.value} is also held by {len(others)} other record(s)"
                    + (f", {len(listed)} of them listed" if listed else "")
                    + ": " + "; ".join(f"{g.caption(o)} ({o})" for o in others[:5])
                    + ". A taxpayer has one PAN, so these are the same taxpayer or a misuse.")
        elif kind == "CIN":
            try:
                cin = india.parse_cin(value)
            except ValueError:
                continue
            if cin.nonprofit and not ctx.store.ontology.is_a(schema, "NonProfit"):
                add("info", "Section 8 company",
                    f"CIN {cin.value} is a not-for-profit (section 8) company. FATF treats non-profits as "
                    "exposed to terrorist-financing abuse; consider recording it as a NonProfit.")
    if len({p.value for p in pans}) > 1:
        add("warning", "Several PANs",
            f"This record holds {len(pans)} PANs ({', '.join(sorted(p.value for p in pans))}). "
            "A taxpayer should have one.")
    return findings


# --- Risk -------------------------------------------------------------------------

def _band(score: int) -> str:
    return next(name for floor, name in BANDS if score >= floor)


@function("risk_score", "Screening priority from 0 to 100: listings, exposure to listed objects, PEP status, "
          "FIU reports and identifier anomalies, each with its reason.", applies_to=("Agent", "FinancialInstrument"))
def risk_score(ctx: Context, entity_id: str) -> dict:
    g = ctx.graph
    start = ctx.node(entity_id)
    reasons: list[str] = []

    direct = 0.0
    for program in g.designations.get(start, ()):
        kind = g.list_kind(program)
        weight = LIST_WEIGHTS.get(kind, 50)
        reasons.append(f"listed: {g.caption(program)} ({kind.replace('_', ' ')}), +{weight}")
        direct = max(direct, weight)
    for program in g.expired.get(start, ()):
        kind = g.list_kind(program)
        weight = LIST_WEIGHTS.get(kind, 50) * LAPSED_FACTOR
        reasons.append(f"formerly listed: {g.caption(program)} (ended), +{weight:.0f}")
        direct = max(direct, weight)

    exposed, exposed_reason = 0.0, ""
    for hit in g.exposure(start, max(HOP_DECAY)):
        if hit.distance == 0:
            continue
        weight = max((LIST_WEIGHTS.get(k, 50) for k in g.kinds(hit.node)), default=0)
        points = weight * hit.confidence * HOP_DECAY[hit.distance]
        if points > exposed:
            exposed = points
            exposed_reason = (f"{hit.distance} link(s) from {g.caption(hit.node)} "
                              f"({', '.join(sorted(g.kinds(hit.node))).replace('_', ' ')}), "
                              f"path confidence {hit.confidence:.2f}, +{points:.0f}")
    if exposed_reason:
        reasons.append(exposed_reason)

    pep = 0
    if g.schema(start) == "Person":
        status = pep_status(ctx, entity_id)
        if status["pep"]:
            pep = PEP_POINTS
            reasons.append(f"politically exposed person: enhanced due diligence, +{PEP_POINTS}")
        elif status["rca"]:
            pep = RCA_POINTS
            reasons.append(f"relative or close associate of a PEP, +{RCA_POINTS}")

    strs = [s.node for s in g.adjacency.get(start, ())
            if s.edge == "REPORTED_IN" and s.forward
            and "str" in ctx.store.values(s.node, "report_type")]
    reports = min(STR_MAX, STR_POINTS * len(strs))
    if strs:
        reasons.append(f"{len(strs)} suspicious transaction report(s), +{reports}")

    anomalies = 0
    if ctx.store.ontology.is_a(g.schema(start), "Agent"):
        warnings = [f for f in identifier_checks(ctx, entity_id) if f["severity"] == "warning"]
        anomalies = min(ANOMALY_MAX, ANOMALY_POINTS * len(warnings))
        for finding in warnings:
            reasons.append(f"{finding['check']}: {finding['message'].split('. ')[0]}, +{ANOMALY_POINTS}")

    shown: dict[str, patterns.Finding] = {}
    for finding in ctx.flows.findings(start):
        shown.setdefault(finding.pattern, finding)
    flagged = min(PATTERN_MAX, sum(f.points for f in shown.values()))
    for finding in shown.values():
        reasons.append(f"{finding.title}: {finding.summary}, +{finding.points}")
    if sum(f.points for f in shown.values()) > PATTERN_MAX:
        reasons.append(f"(transaction patterns count for at most +{PATTERN_MAX})")

    score = int(round(min(100.0, max(direct, exposed) + pep + reports + anomalies + flagged)))
    return {
        "score": score,
        "band": _band(score),
        "components": {"listing": round(direct), "exposure": round(exposed), "pep": pep,
                       "reports": reports, "identifiers": anomalies, "patterns": flagged},
        "reasons": reasons or ["no listing, exposure, PEP status, reports, identifier anomaly or transaction "
                               "pattern found"],
    }


@function("transaction_patterns", "Money in and out across the object's accounts, UPI IDs and wallets, its main "
          "counterparties, and the typologies it shows: structuring, fan-in, fan-out, pass-through, round trips, "
          "non-profit payments to businesses.", applies_to=("Agent", "FinancialInstrument"))
def transaction_patterns(ctx: Context, entity_id: str) -> dict:
    node = ctx.node(entity_id)
    party = ctx.flows.party(node)
    if party is None:
        return {"party": [ctx.label(node)], "instruments": [], "totals": None, "counterparties": [], "findings": []}
    flows = ctx.flows

    def label(node_id: str) -> dict:
        return ctx.label(node_id) if node_id in ctx.graph.nodes else {"id": node_id, "caption": node_id}

    def detail(transfer_id: str) -> dict:
        t = flows.transfers[transfer_id]
        return {"id": t.id, "date": t.day.isoformat() if t.day else None, "amount": t.amount, "currency": t.currency,
                "channel": t.channel, "reference": t.reference, "from": label(t.source), "to": label(t.target),
                "confidence": t.confidence}

    days = [f.transfer.day for f in party.inflows + party.outflows if f.transfer.day]
    counter: dict[tuple, dict] = {}
    for direction, items in (("in", party.inflows), ("out", party.outflows)):
        for f in items:
            entry = counter.setdefault(f.counterparty, {"party": [label(n) for n in f.counterparty],
                                                        "in": 0.0, "out": 0.0, "count": 0})
            entry[direction] += f.transfer.inr or 0
            entry["count"] += 1
    return {
        "party": [label(n) for n in party.nodes],
        "instruments": [label(n) for n in sorted(party.instruments)],
        "totals": {
            "in": sum(f.transfer.inr or 0 for f in party.inflows), "transfers_in": len(party.inflows),
            "out": sum(f.transfer.inr or 0 for f in party.outflows), "transfers_out": len(party.outflows),
            "first": min(days).isoformat() if days else None, "last": max(days).isoformat() if days else None,
        },
        "counterparties": sorted(counter.values(), key=lambda c: -(c["in"] + c["out"]))[:8],
        "findings": [{"pattern": f.pattern, "title": f.title, "points": f.points, "summary": f.summary,
                      "start": f.start.isoformat() if f.start else None, "end": f.end.isoformat() if f.end else None,
                      "amount": f.amount, "transfers": [detail(t) for t in f.transfers]}
                     for f in party.findings],
    }


# --- Cases --------------------------------------------------------------------------

@function("case_summary", "Status, subjects with their risk scores, evidence and the case's action history.",
          applies_to=("Case",))
def case_summary(ctx: Context, entity_id: str) -> dict:
    record = ctx.store.merged(entity_id, ctx.graph.groups)
    if record is None:
        raise FunctionError(f"no object {entity_id!r}")
    values: dict[str, list[str]] = {}
    for v in record["values"]:
        values.setdefault(v["prop"], []).append(v["value"])
    subjects, evidence = [], []
    for link in record["links"]:
        item = {"id": link["other_id"], "caption": link["other_caption"], "schema": link["other_schema"],
                "props": link["props"]}
        if link["schema"] == "CASE_SUBJECT":
            try:
                item["risk"] = risk_score(ctx, link["other_id"])
            except FunctionError:
                item["risk"] = None
            subjects.append(item)
        elif link["schema"] == "CASE_EVIDENCE":
            evidence.append(item)
    marked: dict[str, set[str]] = {}
    for row in ctx.store.db.execute("SELECT run_id, marking FROM action_run_markings"):
        marked.setdefault(row["run_id"], set()).add(row["marking"])
    history = [
        dict(row) for row in ctx.store.db.execute(
            "SELECT id, action, run_by, submitted_at, status, message FROM action_runs "
            "WHERE params LIKE ? OR edits LIKE ? ORDER BY submitted_at", (f"%{entity_id}%", f"%{entity_id}%"))
        if ctx.store.may_see(marked.get(row["id"], ()))
    ]
    return {
        "status": (values.get("status") or ["?"])[0],
        "priority": (values.get("priority") or ["?"])[0],
        "subjects": sorted(subjects, key=lambda s: -(s["risk"] or {}).get("score", 0)),
        "evidence": evidence,
        "history": history,
    }


@function("case_is_open", "Whether a case can still be worked: an error message if it is closed.")
def case_is_open(ctx: Context, entity_id: str) -> str | None:
    statuses = ctx.store.values(entity_id, "status")
    if not statuses:
        return f"{entity_id} is not a case"
    return "the case is closed; reopen it first" if statuses[0] == "closed" else None


@function("alert_is_open", "Whether an alert still needs a decision: an error message if it was dismissed or escalated.")
def alert_is_open(ctx: Context, entity_id: str) -> str | None:
    statuses = ctx.store.values(entity_id, "status")
    if not statuses:
        return f"{entity_id} is not an alert"
    return None if statuses[0] == "open" else f"the alert is already {statuses[0]}"


@function("case_is_closed", "An error message unless the case is closed.")
def case_is_closed(ctx: Context, entity_id: str) -> str | None:
    return None if ctx.store.values(entity_id, "status")[:1] == ["closed"] else "the case is not closed"
