"""Transaction patterns: money-laundering and terrorist-financing typologies over transfers.

Transfers are TRANSFERRED_TO links between accounts, UPI IDs, wallets or
agents, with an amount, a channel and a date (the link's valid_from). They
come from mapped bank files, from `record-transfer`, or from any other source.

Patterns are about people and organizations, not single accounts, so each
account, UPI ID or wallet is grouped under its holder (HOLDS_ACCOUNT,
CONTROLS_WALLET, or the account a UPI ID pays into). Money that reaches
someone's UPI ID and leaves from their bank account is theirs on both sides,
and moving money between their own accounts is not a transfer to anyone. An
instrument nobody is known to hold, such as an outside payer's UPI ID, is a
party of its own.

The typologies, with their defaults (constants below):

    structuring      3 or more transfers within 10% under a threshold
                     (₹50,000, ₹2,00,000 or ₹10,00,000) within 7 days, in
                     or out. Amounts kept just under the points where a PAN
                     is needed for a cash deposit, where cash receipts from
                     one person stop being allowed, or where cash transaction
                     reports start.
    fan_in           4 or more different senders within 7 days: a collection
                     account, typical of money mules.
    fan_out          4 or more different receivers within 7 days: dispersal.
    pass_through     ₹1,00,000 or more in, and 80% or more of it out again,
                     within 3 days: money that does not stay.
    round_trip       money that comes back to where it started through up to
                     4 parties within 30 days, each step on or after the last.
    npo_to_business  a non-profit paying ₹1,00,000 or more to businesses:
                     FATF Recommendation 8's concern, charities used to move funds.

Only transfers the viewer may see count (security.py), so the same person can
show a pattern to an analyst holding `kyc` and none to one without it. A
pattern is a reason to look, not a finding of fact: thresholds are crude, and
transfers in other currencies count only for fan-in, fan-out and round trips.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from .graph import Graph
from .store import CURRENT, SCHEMA_PROP, Store

THRESHOLDS = {
    50_000: "₹50,000, above which a cash deposit needs a PAN",
    2_00_000: "₹2,00,000, the most cash one person may receive from another in a day",
    10_00_000: "₹10,00,000, above which cash transactions are reported to FIU-IND",
}
BELOW = 0.10
STRUCTURING_COUNT = 3
WINDOW_DAYS = 7
FAN_MIN = 4
PASS_DAYS = 3
PASS_SHARE = 0.8
PASS_MIN = 1_00_000
ROUND_DAYS = 30
ROUND_MAX_HOPS = 4
NPO_MIN = 1_00_000

PATTERNS = {
    "structuring": ("Amounts just under a threshold", 10),
    "fan_in": ("Many senders", 10),
    "fan_out": ("Many receivers", 5),
    "pass_through": ("Money in and straight out", 10),
    "round_trip": ("Money that comes back", 15),
    "npo_to_business": ("Non-profit paying businesses", 10),
}
HOLDING = ("HOLDS_ACCOUNT", "CONTROLS_WALLET")


def rupees(amount: float) -> str:
    """₹ with Indian digit grouping: ₹2,39,400."""
    whole = f"{abs(amount):.0f}"
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        whole = ",".join(([head] if head else []) + groups + [tail])
    return ("-" if amount < 0 else "") + "₹" + whole


def _day(text: str | None) -> date | None:
    if not text or len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


@dataclass(frozen=True)
class Transfer:
    id: str
    source: str  # graph nodes (canonical)
    target: str
    amount: float | None
    currency: str
    day: date | None
    channel: str | None
    reference: str | None
    confidence: float

    @property
    def inr(self) -> float | None:
        return self.amount if self.currency.upper() == "INR" else None


@dataclass
class Finding:
    pattern: str
    summary: str
    transfers: list[str]
    start: date | None = None
    end: date | None = None
    amount: float | None = None

    @property
    def title(self) -> str:
        return PATTERNS[self.pattern][0]

    @property
    def points(self) -> int:
        return PATTERNS[self.pattern][1]


@dataclass
class Flow:
    """One transfer as one party sees it."""

    transfer: Transfer
    counterparty: tuple[str, ...]


@dataclass
class Party:
    nodes: tuple[str, ...]
    instruments: set[str] = field(default_factory=set)
    inflows: list[Flow] = field(default_factory=list)
    outflows: list[Flow] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)


class Flows:
    """Every visible transfer, grouped by party, with the patterns each party shows."""

    def __init__(self, store: Store, graph: Graph):
        self.graph = graph
        self.transfers = self._load(store)
        self._parties: dict[str, tuple[str, ...]] = {}
        self.parties: dict[tuple[str, ...], Party] = {}
        for t in self.transfers.values():
            source, target = self.party_of(t.source), self.party_of(t.target)
            if set(source) & set(target):
                continue  # between someone's own accounts
            self._party(source, t.source).outflows.append(Flow(t, target))
            self._party(target, t.target).inflows.append(Flow(t, source))
        for party in self.parties.values():
            party.inflows.sort(key=lambda f: (f.transfer.day or date.min, f.transfer.id))
            party.outflows.sort(key=lambda f: (f.transfer.day or date.min, f.transfer.id))
            party.findings = (_structuring(party) + _fan(party, "in") + _fan(party, "out") + _pass_through(party)
                              + _npo_to_business(party, graph))
        for key, finding in _round_trips(self.parties):
            self.parties[key].findings.append(finding)

    # Loading

    def _load(self, store: Store) -> dict[str, Transfer]:
        rows = store.db.execute(
            "SELECT e.id, e.source_id, e.target_id, s.prop, s.value, s.valid_from, s.confidence FROM edges e "
            "JOIN statements s ON s.subject_id = e.id JOIN datasets d ON d.id = s.dataset "
            f"WHERE e.schema = 'TRANSFERRED_TO' AND {CURRENT} AND {store.vis()}")
        raw: dict[str, dict] = {}
        for r in rows:
            item = raw.setdefault(r["id"], {"source": r["source_id"], "target": r["target_id"], "props": {},
                                            "exists": False, "valid_from": None, "confidence": 0.0})
            if r["prop"] == SCHEMA_PROP:
                item["exists"] = True
                item["valid_from"] = item["valid_from"] or r["valid_from"]
                item["confidence"] = max(item["confidence"], r["confidence"])
            else:
                item["props"].setdefault(r["prop"], r["value"])
        found = {}
        g = self.graph
        for edge_id, item in raw.items():
            source, target = g.canonical(item["source"]), g.canonical(item["target"])
            if not item["exists"] or source not in g.nodes or target not in g.nodes:
                continue
            try:
                amount = float(item["props"]["amount"]) if "amount" in item["props"] else None
            except ValueError:
                amount = None
            found[edge_id] = Transfer(edge_id, source, target, amount, item["props"].get("currency") or "INR",
                                      _day(item["valid_from"]), item["props"].get("channel"),
                                      item["props"].get("reference"), item["confidence"])
        return found

    def party_of(self, node: str) -> tuple[str, ...]:
        """Who a node's money belongs to: its holders, or the node itself."""
        if node not in self._parties:
            g = self.graph
            holders = {s.node for s in g.adjacency.get(node, ()) if s.edge in HOLDING and not s.forward}
            if not holders:  # a UPI ID: the holders of the account it pays into
                for step in g.adjacency.get(node, ()):
                    if step.edge == "LINKED_ACCOUNT" and step.forward:
                        holders |= {s.node for s in g.adjacency.get(step.node, ())
                                    if s.edge in HOLDING and not s.forward}
            self._parties[node] = tuple(sorted(holders)) or (node,)
        return self._parties[node]

    def _party(self, key: tuple[str, ...], instrument: str) -> Party:
        party = self.parties.setdefault(key, Party(key))
        if instrument not in key:
            party.instruments.add(instrument)
        return party

    # Reading

    def party(self, node: str) -> Party | None:
        """The party a node belongs to, or that it is. None if it has no transfers."""
        node = self.graph.canonical(node)
        key = self.party_of(node)
        if key in self.parties:
            return self.parties[key]
        return next((p for k, p in self.parties.items() if node in k), None)

    def findings(self, node: str) -> list[Finding]:
        party = self.party(node)
        return party.findings if party else []

    def nodes_with(self, patterns: set[str] | None = None) -> set[str]:
        """Parties (and their instruments) showing any of these patterns, or any pattern."""
        found = set()
        for key, party in self.parties.items():
            if any(patterns is None or f.pattern in patterns for f in party.findings):
                found |= set(key) | party.instruments
        return found

    def counts(self) -> dict[str, int]:
        """How many parties show each pattern."""
        counts: dict[str, int] = defaultdict(int)
        for party in self.parties.values():
            for pattern in {f.pattern for f in party.findings}:
                counts[pattern] += 1
        return dict(sorted(counts.items(), key=lambda kv: -kv[1]))


def flows(store: Store, graph: Graph) -> Flows:
    """The graph's Flows, built once: the graph is built for one view of the store and kept while data stands still."""
    cached = getattr(graph, "_flows", None)
    if cached is None:
        cached = Flows(store, graph)
        graph._flows = cached
    return cached


# --- Typologies -------------------------------------------------------------------

def _dated(flows: list[Flow]) -> list[Flow]:
    return [f for f in flows if f.transfer.day]


def _windows(flows: list[Flow], days: int):
    """Each run of flows starting at one flow and ending within `days` of it."""
    flows = _dated(flows)
    end = 0
    for start, first in enumerate(flows):
        limit = first.transfer.day + timedelta(days=days)
        end = max(end, start)
        while end + 1 < len(flows) and flows[end + 1].transfer.day <= limit:
            end += 1
        yield flows[start:end + 1]


def _span(window: list[Flow]) -> str:
    days = (window[-1].transfer.day - window[0].transfer.day).days + 1
    return f"{days} day{'s' if days > 1 else ''}"


def _structuring(party: Party) -> list[Finding]:
    found = []
    for direction, flows in (("in", party.inflows), ("out", party.outflows)):
        for threshold, meaning in THRESHOLDS.items():
            near = [f for f in flows if f.transfer.inr is not None and threshold * (1 - BELOW) <= f.transfer.inr < threshold]
            best = max(_windows(near, WINDOW_DAYS), key=len, default=[])
            if len(best) >= STRUCTURING_COUNT:
                amounts = [f.transfer.inr for f in best]
                found.append(Finding(
                    "structuring",
                    f"{len(best)} {'payments in' if direction == 'in' else 'payments out'} of "
                    f"{rupees(min(amounts))} to {rupees(max(amounts))} within {_span(best)}, just under {meaning}",
                    [f.transfer.id for f in best], best[0].transfer.day, best[-1].transfer.day, sum(amounts)))
    return found


def _fan(party: Party, direction: str) -> list[Finding]:
    flows = party.inflows if direction == "in" else party.outflows
    best: list[Flow] = []
    for window in _windows(flows, WINDOW_DAYS):
        if len({f.counterparty for f in window}) > len({f.counterparty for f in best}):
            best = window
    others = {f.counterparty for f in best}
    if len(others) < FAN_MIN:
        return []
    total = sum(f.transfer.inr or 0 for f in best)
    who = "senders" if direction == "in" else "receivers"
    return [Finding("fan_in" if direction == "in" else "fan_out",
                    f"{len(others)} different {who} within {_span(best)}" + (f", {rupees(total)} in all" if total else ""),
                    [f.transfer.id for f in best], best[0].transfer.day, best[-1].transfer.day, total or None)]


def _pass_through(party: Party) -> list[Finding]:
    ins, outs = _dated(party.inflows), _dated(party.outflows)
    best = None
    for first in ins:
        start, end = first.transfer.day, first.transfer.day + timedelta(days=PASS_DAYS)
        got = [f for f in ins if start <= f.transfer.day <= end and f.transfer.inr]
        sent = [f for f in outs if start <= f.transfer.day <= end and f.transfer.inr]
        received, paid = sum(f.transfer.inr for f in got), sum(f.transfer.inr for f in sent)
        if received >= PASS_MIN and paid >= PASS_SHARE * received and (best is None or received > best[0]):
            best = (received, paid, got, sent)
    if best is None:
        return []
    received, paid, got, sent = best
    window = sorted(got + sent, key=lambda f: f.transfer.day)
    share = min(paid / received, 1)
    return [Finding("pass_through",
                    f"{rupees(received)} in and {rupees(paid)} out within {_span(window)} "
                    f"({share:.0%} of what came in went out again)",
                    [f.transfer.id for f in window], window[0].transfer.day, window[-1].transfer.day, received)]


def _is_business(graph: Graph, node: str) -> bool:
    schema = graph.schema(node)
    o = graph.ontology
    return (o.is_a(schema, "Organization")
            and not any(o.is_a(schema, t) for t in ("NonProfit", "GovernmentBody", "FinancialInstitution")))


def _npo_to_business(party: Party, graph: Graph) -> list[Finding]:
    if not any(graph.ontology.is_a(graph.schema(n), "NonProfit") for n in party.nodes):
        return []
    paid = [f for f in party.outflows if f.transfer.inr and any(_is_business(graph, n) for n in f.counterparty)]
    total = sum(f.transfer.inr for f in paid)
    if total < NPO_MIN:
        return []
    names = sorted({graph.caption(n) for f in paid for n in f.counterparty})
    dated = [f.transfer.day for f in paid if f.transfer.day]
    return [Finding("npo_to_business", f"A non-profit paid {rupees(total)} to {', '.join(names)}",
                    [f.transfer.id for f in paid], min(dated, default=None), max(dated, default=None), total)]


def _round_trips(parties: dict[tuple[str, ...], Party]) -> list[tuple[tuple[str, ...], Finding]]:
    """Cycles of dated transfers back to their start, each step on or after the one before."""
    found = []
    seen: set[frozenset] = set()

    def walk(start, at, path, transfers, first_day, last_day):
        if len(path) > ROUND_MAX_HOPS:
            return
        for flow in _dated(parties[at].outflows) if at in parties else ():
            day = flow.transfer.day
            if day < last_day or (day - first_day).days > ROUND_DAYS:
                continue
            nxt = flow.counterparty
            if nxt == start and len(path) >= 2:
                cycle = frozenset(transfers + [flow.transfer.id])
                if cycle not in seen:
                    seen.add(cycle)
                    found.append((path, transfers + [flow.transfer.id], first_day, day))
            elif nxt not in path:
                walk(start, nxt, path + [nxt], transfers + [flow.transfer.id], first_day, day)

    for key, party in parties.items():
        for flow in _dated(party.outflows):
            walk(key, flow.counterparty, [key, flow.counterparty], [flow.transfer.id],
                 flow.transfer.day, flow.transfer.day)
    results = []
    for path, transfers, start, end in found:
        hops = len(path)
        for member in path:
            results.append((member, Finding(
                "round_trip",
                f"Money went round {hops} parties and came back within {(end - start).days + 1} day(s)",
                transfers, start, end)))
    return results
