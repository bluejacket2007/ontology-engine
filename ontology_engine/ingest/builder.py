"""Shared building blocks for importers.

Importers subclass GraphBuilder: they collect nodes and links in memory, then
write them in one pass. They use its helpers for places, identifiers,
documents and sanctions programs, so every source produces the same node id
for the same country, city, address, passport or wallet. Records from
different sources that share one are then connected.
"""

from __future__ import annotations

import re

from .. import countries, india
from ..model import Link, Node, document_id, identifier_id, make_id
from ..names import normalize
from ..store import Writer


class GraphBuilder:
    def __init__(self) -> None:
        self.nodes: dict[str, tuple[Node, str | None]] = {}
        self.links: dict[str, tuple[Link, str | None]] = {}

    def emit(self, node: Node, record_id: str | None) -> str:
        """Add a node, merging its properties into any node with the same id."""
        existing = self.nodes.get(node.id)
        if existing is None:
            self.nodes[node.id] = (node, record_id)
        else:
            for prop, values in node.props.items():
                for value in values:
                    existing[0].add(prop, value)
        return node.id

    def link(self, schema: str, source: str, target: str, record_id: str | None,
             confidence: float = 1.0, valid_from: str | None = None, valid_to: str | None = None,
             key: str = "", **props: str) -> None:
        """Add a link, merging it with any identical one at the higher confidence."""
        if source == target:
            return
        link = Link(schema, source, target, confidence=confidence, valid_from=valid_from,
                    valid_to=valid_to, key=key)
        for prop, value in props.items():
            link.add(prop, value)
        existing = self.links.get(link.edge_id())
        if existing is None:
            self.links[link.edge_id()] = (link, record_id)
            return
        existing[0].confidence = max(existing[0].confidence, confidence)
        existing[0].valid_from = existing[0].valid_from or valid_from
        existing[0].valid_to = existing[0].valid_to or valid_to
        for prop, values in link.props.items():
            for value in values:
                existing[0].add(prop, value)

    def write(self, writer: Writer) -> None:
        # All nodes first: links need both ends stored.
        for node, record_id in self.nodes.values():
            writer.node(node, record_id)
        for link, record_id in self.links.values():
            writer.link(link, record_id)

    # --- Reference data -----------------------------------------------------

    def program(self, node_id: str, code: str, name: str, authority: str,
                list_kind: str | None = None, country: str | None = None) -> str:
        node = Node(node_id, "SanctionsProgram")
        node.add("name", name)
        node.add("authority", authority)
        node.add("program_code", code)
        node.add("list_kind", list_kind)
        node.add("country", country)
        return self.emit(node, None)

    def country(self, name: str, create: bool = True) -> tuple[str | None, str | None]:
        """Node id and ISO code for a country name, or a region named in its place.

        OFAC writes some regions as 'Region: X'. Unknown names become regions
        if `create`, else (None, None).
        """
        name = name.strip()
        name = name[len("region:"):].strip() if name.lower().startswith("region:") else name
        code = countries.lookup(name)
        if code:
            node = Node(f"country-{code}", "Country")
            node.add("name", countries.COUNTRIES[code])
            node.add("country", code)
            return self.emit(node, None), code
        known, parent = countries.region_country(name)
        if not (known or create):
            return None, None
        parent_id = self.country(countries.COUNTRIES[parent])[0] if parent else None
        return self.region(name, parent_id, parent, None), parent

    def region(self, name: str, parent_id: str | None, code: str | None, record_id: str | None) -> str:
        """A province, state or named region, inside its country when known."""
        node = Node(make_id("region", code or "", normalize(name)), "Region")
        node.add("name", name)
        node.add("country", code)
        self.emit(node, record_id)
        if parent_id:
            self.link("LOCATED_IN", node.id, parent_id, record_id)
        return node.id

    def city(self, name: str, parent_id: str | None, code: str | None, record_id: str | None) -> str:
        # Keyed by country, not region, so the same city from a source that
        # gives its province and one that does not is one node.
        node = Node(make_id("city", code or parent_id or "", normalize(name)), "City")
        node.add("name", name)
        node.add("country", code)
        self.emit(node, record_id)
        if parent_id:
            self.link("LOCATED_IN", node.id, parent_id, record_id)
        return node.id

    def place(self, record_id: str | None, city: str = "", region: str = "", country: str = "",
              create_country: bool = False) -> tuple[str | None, str | None]:
        """Most specific node for a place given as city, region and country, and its ISO code."""
        parent_id, code = self.country(country, create=create_country) if country else (None, None)
        if region:
            parent_id = self.region(region, parent_id, code, record_id)
        if city:
            return self.city(city, parent_id, code, record_id), code
        return parent_id, code

    def address(self, record_id: str | None, street: str = "", city: str = "", region: str = "",
                postal: str = "", country: str = "", full: str | None = None) -> str | None:
        """An address node inside its city, or the most specific place if there is no street."""
        parent_id, code = self.place(record_id, city, region, country, create_country=True)
        if not street:
            return parent_id
        full = full or ", ".join(p for p in (street, city, region, postal, country) if p)
        node = Node(make_id("address", normalize(full)), "Address")
        node.add("full", full)
        node.add("street", street)
        node.add("postal_code", postal)
        node.add("country", code)
        self.emit(node, record_id)
        if parent_id:
            self.link("LOCATED_IN", node.id, parent_id, record_id)
        return node.id

    def identifier(self, owner_id: str, schema: str, value: str, record_id: str | None) -> str:
        """An Email, Phone or Website node, linked to its owner."""
        node = Node(identifier_id(schema, value), schema)
        node.add("value", value)
        self.emit(node, record_id)
        self.link("HAS_IDENTIFIER", owner_id, node.id, record_id)
        return node.id

    def document(self, owner_id: str, record_id: str | None, doc_type: str, number: str,
                 country_code: str | None = None, issued: str | None = None,
                 expires: str | None = None, note: str | None = None) -> str:
        """An IdentityDocument node, linked to its holder."""
        node = Node(document_id(doc_type, number, country_code), "IdentityDocument")
        node.add("name", f"{doc_type} {number}" + (f" ({country_code.upper()})" if country_code else ""))
        node.add("value", number)
        node.add("doc_type", doc_type)
        node.add("country", country_code)
        node.add("issue_date", issued)
        node.add("expiry_date", expires)
        node.add("notes", note)
        self.emit(node, record_id)
        self.link("HAS_IDENTIFIER", owner_id, node.id, record_id)
        return node.id

    # --- India --------------------------------------------------------------

    def state(self, state: india.State) -> str:
        """Node for an Indian state or union territory, inside India."""
        node = Node(state.node_id, "Region")
        node.add("name", state.name)
        for alias in state.aliases:
            node.add("alias", alias)
        node.add("country", "in")
        node.add("iso_code", state.iso)
        for code in state.gst:
            node.add("gst_code", code)
        node.add("subdivision_type", state.kind)
        self.emit(node, None)
        self.link("LOCATED_IN", node.id, self.country("India")[0], None)
        return node.id

    def indian_address(self, text: str, record_id: str | None) -> str:
        """An Address node for free text from an Indian source, inside the state it names."""
        text = " ".join(text.split())
        state = india.find_state(text)
        node = Node(make_id("address", normalize(text)), "Address")
        node.add("full", text)
        node.add("country", "in" if state else None)
        self.emit(node, record_id)
        if state:
            self.link("LOCATED_IN", node.id, self.state(state), record_id)
        return node.id

    def pan(self, owner_id: str | None, value: str, record_id: str | None) -> str:
        """A PAN node, linked to its holder. Raises ValueError for an invalid PAN."""
        parsed = india.parse_pan(value)
        node = Node(identifier_id("PAN", parsed.value), "PAN")
        node.add("value", parsed.value)
        node.add("holder_type", parsed.holder_type)
        self.emit(node, record_id)
        if owner_id:
            self.link("HAS_IDENTIFIER", owner_id, node.id, record_id)
        return node.id

    def gstin(self, owner_id: str | None, value: str, record_id: str | None) -> str:
        """A GSTIN node, linked to the PAN inside it and the state that issued it."""
        parsed = india.parse_gstin(value)
        node = Node(identifier_id("GSTIN", parsed.value), "GSTIN")
        node.add("value", parsed.value)
        self.emit(node, record_id)
        # The GSTIN's holder is by construction the holder of its PAN.
        self.link("DERIVED_FROM", node.id, self.pan(owner_id, parsed.pan.value, record_id), record_id)
        if parsed.state:
            self.link("REGISTERED_IN", node.id, self.state(parsed.state), record_id)
        if owner_id:
            self.link("HAS_IDENTIFIER", owner_id, node.id, record_id)
        return node.id

    def cin(self, owner_id: str | None, value: str, record_id: str | None) -> str:
        """A CIN node with what it encodes, linked to the state of registration."""
        parsed = india.parse_cin(value)
        node = Node(identifier_id("CIN", parsed.value), "CIN")
        node.add("value", parsed.value)
        node.add("listed", parsed.listed)
        node.add("industry_code", parsed.industry_code)
        node.add("incorporation_year", parsed.year)
        node.add("company_class", parsed.class_name)
        self.emit(node, record_id)
        if parsed.state:
            self.link("REGISTERED_IN", node.id, self.state(parsed.state), record_id)
        if owner_id:
            self.link("HAS_IDENTIFIER", owner_id, node.id, record_id)
        return node.id

    def aadhaar(self, owner_id: str | None, value: str, record_id: str | None) -> str:
        """An Aadhaar node keyed by a hash of the number; only the masked form is stored."""
        parsed = india.parse_aadhaar(value)
        node = Node(make_id("aadhaar", parsed.token), "Aadhaar")
        node.add("value", parsed.masked)
        self.emit(node, record_id)
        if owner_id:
            self.link("HAS_IDENTIFIER", owner_id, node.id, record_id)
        return node.id

    def bank_branch(self, ifsc: str, record_id: str | None) -> str:
        """A BankBranch node for an IFSC, linked to its bank."""
        parsed = india.parse_ifsc(ifsc)
        bank = Node(make_id("bank", parsed.bank_code), "FinancialInstitution")
        bank.add("name", parsed.bank_name)
        bank.add("bank_code", parsed.bank_code)
        self.emit(bank, None)
        branch = Node(make_id("bankbranch", parsed.value), "BankBranch")
        branch.add("name", f"{parsed.bank_name}, branch {parsed.branch_code}")
        branch.add("ifsc", parsed.value)
        self.emit(branch, record_id)
        self.link("BRANCH_OF", branch.id, bank.id, record_id)
        return branch.id

    def bank_account(self, owner_id: str | None, number: str, ifsc: str, record_id: str | None) -> str:
        """An Indian bank account. Account numbers are unique within a bank, so the id uses the bank code."""
        parsed = india.parse_ifsc(ifsc)
        digits = re.sub(r"[^0-9A-Za-z]", "", number).upper()
        if not digits:
            raise ValueError("empty account number")
        node = Node(make_id("bankaccount", parsed.bank_code, digits), "BankAccount")
        node.add("account_number", digits)
        node.add("currency", "INR")
        self.emit(node, record_id)
        self.link("ACCOUNT_AT", node.id, self.bank_branch(ifsc, record_id), record_id)
        if owner_id:
            self.link("HOLDS_ACCOUNT", owner_id, node.id, record_id)
        return node.id

    def upi(self, owner_id: str | None, value: str, record_id: str | None,
            account_id: str | None = None) -> str:
        """A UPI ID, linked to its holder and, when known, the account it pays into."""
        parsed = india.parse_upi(value)
        node = Node(identifier_id("UpiId", parsed.value), "UpiId")
        node.add("address", parsed.value)
        node.add("provider", parsed.provider)
        self.emit(node, record_id)
        if owner_id:
            self.link("HOLDS_ACCOUNT", owner_id, node.id, record_id)
        if account_id:
            self.link("LINKED_ACCOUNT", node.id, account_id, record_id)
        return node.id

    def phone(self, owner_id: str, value: str, record_id: str | None, country: str | None = None) -> str:
        """A Phone node. With country "in", Indian mobile numbers get their +91 prefix."""
        if country == "in":
            e164 = india.indian_mobile(value)
            if e164:
                value = "+" + e164
        return self.identifier(owner_id, "Phone", value, record_id)

    def india_identifier(self, owner_id: str, value: str, record_id: str | None,
                         kind: str | None = None) -> tuple[str, str]:
        """Detect (or take) the kind of an Indian identifier and add it. Returns (kind, node id).

        Raises ValueError when the value is not a valid identifier of that kind.
        """
        if kind in (None, "", "auto"):
            detected = india.detect(value)
            if detected is None:
                raise ValueError(india.explain(value))
            kind = detected.kind
        builders = {
            "pan": self.pan,
            "gstin": self.gstin,
            "cin": self.cin,
            "aadhaar": self.aadhaar,
            "upi": self.upi,
            "phone": lambda owner, v, rec: self.phone(owner, v, rec, country="in"),
            "email": lambda owner, v, rec: self.identifier(owner, "Email", v.strip().lower(), rec),
        }
        if kind not in builders:
            raise ValueError(f"unknown identifier kind {kind!r}")
        return kind, builders[kind](owner_id, value, record_id)
