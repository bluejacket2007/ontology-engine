"""Ingest the OFAC Specially Designated Nationals (SDN) list.

Reads OFAC's legacy CSV export (SDN.CSV, ADD.CSV, ALT.CSV). Keeps the entries
under the chosen sanctions programs plus every entry they are linked to, and
maps OFAC's free-text remarks onto the ontology: aliases, birth dates and
places, nationalities, identity documents, crypto wallets, contact details and
"Linked To:" relationships between entries.

Remarks that no rule recognizes are kept as `notes`, so nothing from the
source is lost, and their first words are counted in the run report to show
which rule to write next.
"""

from __future__ import annotations

import csv
import re
import shutil
import urllib.request
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from .. import countries
from ..model import Dataset, Node, identifier_id, make_id
from ..names import NameIndex, normalize
from ..store import Store
from .builder import GraphBuilder

DATASET = Dataset(
    id="ofac_sdn",
    title="OFAC Specially Designated Nationals and Blocked Persons List",
    publisher="US Department of the Treasury, Office of Foreign Assets Control",
    url="https://sanctionslistservice.ofac.treas.gov/",
    license="Public domain (US government work)",
    reliability="A",
)
FILES = ("SDN.CSV", "ADD.CSV", "ALT.CSV")
DOWNLOAD_URL = "https://sanctionslistservice.ofac.treas.gov/api/PublicationPreview/exports/{}"
ENTRY_URL = "https://sanctionssearch.ofac.treas.gov/Details.aspx?id={}"
AUTHORITY = "US Treasury OFAC"

TERRORISM_PROGRAMS = frozenset({"SDGT", "SDT", "FTO"})
PROGRAM_TITLES = {
    "SDGT": "Specially Designated Global Terrorists (E.O. 13224)",
    "SDT": "Specially Designated Terrorists (E.O. 12947)",
    "FTO": "Foreign Terrorist Organizations (INA section 219)",
}

SDN_TYPES = {"individual": "Person", "vessel": "Vessel", "aircraft": "Aircraft"}
# OFAC "Target Type" values that tell us a more specific organization type.
TARGET_TYPES = {
    "Financial Institution": "FinancialInstitution",
    "Charity or Nonprofit Organization": "NonProfit",
    "Civil Society Organization": "NonProfit",
    "Armed Group": "ArmedGroup",
    "Government Entity": "GovernmentBody",
    "Unrecognized Government Entity": "GovernmentBody",
    "State-Owned Enterprise": "Company",
    "Private Company": "Company",
    "Public Company": "Company",
}
# Lower wins when several remarks suggest a type.
SWIFT_PRIORITY, STATED_PRIORITY, DOCUMENT_PRIORITY = 0, 1, 2

DOCUMENT_LABELS = sorted(
    [
        "Passport", "Diplomatic Passport", "National ID No.", "Identification Number",
        "Personal ID Card", "Travel Document Number", "Residency Number",
        "Birth Certificate Number", "Kenyan ID No.", "Moroccan Personal ID No.", "SSN",
        "D.N.I.", "Cedula No.", "C.U.R.P.", "R.F.C.", "RFC", "NIT #", "Italian Fiscal Code",
        "Driver's License No.", "Tax ID No.", "V.A.T. Number", "Registration ID",
        "Registration Number", "Business Registration Document #",
        "Business Registration Number", "Business Number", "Commercial Registry Number",
        "Commercial Registration Number", "Company Number", "UK Company Number",
        "Folio Mercantil No.", "License", "Trade License No.",
        "Economic Register Number (CBLS)", "Chamber of Commerce Number",
        "Istanbul Chamber of Comm. No.", "Central Registration System Number",
        "Unified Social Credit Code (USCC)", "Registered Charity No.", "Permit Number",
        "C.R. No.", "Enterprise Number", "D-U-N-S Number", "Legal Entity Number",
        "Government Gazette Number", "Certificate of Incorporation Number",
        "Public Security and Immigration No.", "Stateless Person ID Card",
        "Refugee ID Card",
    ],
    key=len,
    reverse=True,
)
COMPANY_DOCUMENTS = {
    "Business Registration Document #", "Business Registration Number", "Business Number",
    "Commercial Registry Number", "Commercial Registration Number", "Company Number",
    "UK Company Number", "Folio Mercantil No.", "Trade License No.",
    "Economic Register Number (CBLS)", "Chamber of Commerce Number",
    "Istanbul Chamber of Comm. No.", "Central Registration System Number",
    "Unified Social Credit Code (USCC)", "Certificate of Incorporation Number",
    "D-U-N-S Number", "Legal Entity Number", "Enterprise Number", "C.R. No.",
}
NONPROFIT_DOCUMENTS = {"Registered Charity No."}

AKA_RE = re.compile(r"^([afn])\.k\.a\.\s*(.+)$", re.I)
LINKED_RE = re.compile(r"^Linked To:\s*(.+)$", re.I)
OPERATOR_RE = re.compile(r"^Aircraft Operator\s+(.+)$")
# "Financial Officer of NORTHERN TEST BRIGADE": a role, then an all-caps name,
# which is how OFAC writes the names of other entries.
POSITION_RE = re.compile(r"^(?P<role>.*?\S)\s+of\s+(?:the\s+)?(?P<org>[A-Z0-9][^a-z]*[A-Z][^a-z]*)$")
# "Member ETA", "Member of the X and is a fugitive".
MEMBER_RE = re.compile(
    r"^(?P<role>[Mm]ember)(?:\s+of)?\s+(?:the\s+)?(?P<org>.+?)(?:\s+and\s+(?:is|was|currently)\b.*)?$"
)
# Remarks kept as notes on purpose, mostly because they qualify the
# designation itself. Compared in lower case.
NOTE_PREFIXES = (
    "secondary sanctions risk", "additional sanctions information", "executive order",
    "ifca determination", "all offices", "all branches", "former vessel flag",
    "other vessel flag", "currently incarcerated", "arrested",
)
DOC_RE = re.compile(
    r"^(?P<number>.+?)(?:\s*\((?P<country>[^)]*)\))?"
    r"(?:\s+issued\s+(?P<issued>.+?))?(?:\s+expires\s+(?P<expires>.+?))?$"
)
SELECTORS = (
    (re.compile(r"^Website\s+(\S+)$", re.I), "Website"),
    (re.compile(r"^Email(?:\s+Address)?\s*:?\s*(\S+@\S+)$", re.I), "Email"),
    (re.compile(
        r"^(?:Phone(?:\s+Number)?|Telephone(?:\s+No\.?|\s+Number)?|Fax(?:\s+No\.?|\s+Number)?)"
        r"\s*:?\s*(\+?\d[\d\s().-]{5,})$", re.I), "Phone"),
)
VESSEL_RULES = (
    (re.compile(r"^Vessel Registration Identification IMO\s+(\d+)$"), "imo_number"),
    (re.compile(r"^MMSI\s+(\d+)$"), "mmsi"),
)
AIRCRAFT_RULES = (
    (re.compile(r"^Aircraft Model\s+(.+)$"), "model"),
    (re.compile(r"^Aircraft (?:Construction Number|Manufacturer's Serial Number).*?\)\s*(.+)$"), "serial_number"),
    (re.compile(r"^(?:Previous )?Aircraft Tail Number\s+(.+)$"), "tail_number"),
)
# Minimum name similarity for resolving a name OFAC mentions to an entry.
LINK_THRESHOLD = 0.92

MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


def parse_date(text: str) -> str | None:
    """'01 Jan 1970', 'Jan 1970', '1970' or 'circa 1970' to a (partial) ISO date."""
    text = text.strip().lower().removeprefix("circa").strip()
    if m := re.fullmatch(r"(\d{1,2}) ([a-z]{3})[a-z]* (\d{4})", text):
        if m.group(2) in MONTHS:
            return f"{m.group(3)}-{MONTHS[m.group(2)]:02d}-{int(m.group(1)):02d}"
    if m := re.fullmatch(r"([a-z]{3})[a-z]* (\d{4})", text):
        if m.group(1) in MONTHS:
            return f"{m.group(2)}-{MONTHS[m.group(1)]:02d}"
    if re.fullmatch(r"\d{4}", text):
        return text
    return None


def parse_dates(text: str) -> list[str]:
    """A date or 'X to Y' range. Ranges of up to ten years become each year in them."""
    if " to " not in text:
        date = parse_date(text)
        return [date] if date else []
    start, end = (parse_date(part) for part in text.split(" to ", 1))
    if not (start and end):
        return [d for d in (start, end) if d]
    first, last = int(start[:4]), int(end[:4])
    if first != last and 0 < last - first <= 10:
        return [str(year) for year in range(first, last + 1)]
    return list(dict.fromkeys([start, end]))


def reorder_name(name: str) -> str:
    """OFAC lists people as 'LAST, First'; return 'First LAST'."""
    if "," not in name:
        return name
    last, first = name.split(",", 1)
    return f"{first.strip()} {last.strip()}"


def split_city(city_state: str) -> tuple[str, str]:
    """'London EC3N 1DY' -> ('London', 'EC3N 1DY'). Only the first comma-separated part is kept."""
    words = city_state.split(",")[0].split()
    city = " ".join(w for w in words if not any(c.isdigit() for c in w))
    postal = " ".join(w for w in words if any(c.isdigit() for c in w))
    return city, postal


def rows(path: Path, width: int) -> Iterator[list[str]]:
    """CSV rows padded to `width`, with OFAC's '-0-' null marker as ''."""
    with open(path, encoding="latin-1", newline="") as fh:
        for row in csv.reader(fh):
            if len(row) < 2:  # the end-of-file marker line
                continue
            cells = ["" if c.strip() == "-0-" else c.strip() for c in row[:width]]
            yield cells + [""] * (width - len(cells))


def _strip_remark(part: str) -> str:
    return re.sub(r"^alt\.\s+", "", part, flags=re.I).strip().rstrip(".").strip()


def position_of(text: str, strict: bool) -> tuple[str, str] | None:
    """(role, organization name) for a role such as 'Leader of X'.

    Strict mode, for remarks, needs the organization in capitals as OFAC writes
    entry names. Titles are roles by definition, so any trailing 'of X' counts.
    """
    if m := MEMBER_RE.match(text) or POSITION_RE.match(text):
        return m.group("role"), m.group("org")
    if not strict and " of " in text:
        role, org = text.rsplit(" of ", 1)
        return role.strip(), re.sub(r"^the\s+", "", org.strip(), flags=re.I)
    return None


@dataclass
class Record:
    ent_num: str
    name: str
    sdn_type: str
    programs: list[str]
    title: str
    vessel: dict[str, str]
    remarks: list[str]
    addresses: list[tuple[str, str, str]] = field(default_factory=list)
    aliases: list[tuple[str, str]] = field(default_factory=list)

    @property
    def id(self) -> str:
        return f"ofac-{self.ent_num}"

    @property
    def schema(self) -> str:
        return SDN_TYPES.get(self.sdn_type, "Organization")

    def titles(self) -> list[str]:
        return [t.strip() for t in self.title.split(";") if t.strip()]

    def references(self) -> Iterator[str]:
        """Names of other entries this one mentions."""
        person = self.schema == "Person"
        for part in self.remarks:
            text = _strip_remark(part)
            if m := LINKED_RE.match(text) or OPERATOR_RE.match(text):
                yield m.group(1)
            elif person and (position := position_of(text, strict=True)):
                yield position[1]
        if person:
            for title in self.titles():
                if position := position_of(title, strict=False):
                    yield position[1]
        if self.vessel["owner"]:
            yield self.vessel["owner"]


def read_records(directory: Path) -> dict[str, Record]:
    records = {}
    for row in rows(directory / "SDN.CSV", 12):
        ent_num, name, sdn_type, program, title, call_sign, vessel_type, tonnage, grt, flag, owner, remarks = row
        records[ent_num] = Record(
            ent_num=ent_num,
            name=name,
            sdn_type=sdn_type.lower(),
            programs=[p.strip(" []") for p in program.split("] [") if p.strip(" []")],
            title=title,
            vessel={"call_sign": call_sign, "vessel_type": vessel_type,
                    "tonnage": tonnage or grt, "flag": flag, "owner": owner},
            remarks=[p.strip() for p in re.split(r";\s*", remarks) if p.strip()],
        )
    for ent_num, _, street, city, country, _ in rows(directory / "ADD.CSV", 6):
        if ent_num in records and (street or city or country):
            records[ent_num].addresses.append((street, city, country))
    for ent_num, _, alt_type, alt_name, _ in rows(directory / "ALT.CSV", 5):
        if ent_num in records and alt_name:
            records[ent_num].aliases.append((alt_type.lower(), alt_name))
    return records


class Mapper(GraphBuilder):
    """Maps OFAC records to nodes and links, then writes them in one pass."""

    def __init__(self, records: dict[str, Record]):
        super().__init__()
        self.records = records
        self.index = NameIndex()
        for rec in records.values():
            self.index.add(rec.ent_num, rec.name)
            for _, alias in rec.aliases:
                self.index.add(rec.ent_num, alias)
            for part in rec.remarks:
                if m := AKA_RE.match(_strip_remark(part)):
                    self.index.add(rec.ent_num, m.group(2).strip(" '\""))
        self.unparsed: Counter[str] = Counter()
        self._resolved: dict[str, tuple[str, float] | None] = {}

    # --- Selection and name resolution --------------------------------------

    def resolve(self, name: str) -> tuple[str, float] | None:
        """The entry a name refers to, and how sure we are."""
        if name not in self._resolved:
            self._resolved[name] = self._resolve(name)
        return self._resolved[name]

    def _resolve(self, name: str) -> tuple[str, float] | None:
        exact = self.index.exact(name)
        if exact:
            # Names OFAC mentions are nearly always organizations, so prefer them.
            ranked = sorted(exact, key=lambda k: (self.records[k].sdn_type == "individual", int(k)))
            return ranked[0], 1.0 if len(exact) == 1 else 0.8
        matches = self.index.search(name, limit=1, threshold=LINK_THRESHOLD)
        return (matches[0].key, matches[0].score) if matches else None

    def select(self, programs: Iterable[str] | None) -> set[str]:
        """Entries under `programs` (all if None), plus every entry they mention."""
        if programs is None:
            return set(self.records)
        wanted = {p.upper() for p in programs}
        selected = {k for k, rec in self.records.items() if wanted & set(rec.programs)}
        queue = list(selected)
        while queue:
            for name in self.records[queue.pop()].references():
                target = self.resolve(name)
                if target and target[0] not in selected:
                    selected.add(target[0])
                    queue.append(target[0])
        return selected

    # --- OFAC-specific nodes ------------------------------------------------

    def ofac_program(self, code: str) -> str:
        title = f"OFAC {code}" + (f": {PROGRAM_TITLES[code]}" if code in PROGRAM_TITLES else "")
        return self.program(f"ofac-program-{code.lower()}", code, title, AUTHORITY)

    def birthplace(self, text: str, record_id: str) -> str | None:
        """Most specific node for a place of birth such as 'Nahia, Giza, Egypt'.

        Only the first part (the most specific) and a recognized country are kept.
        """
        parts = [p.strip() for p in text.split(",") if p.strip()]
        if not parts:
            return None
        country = parts[-1] if self.country(parts[-1], create=False)[0] else ""
        if country:
            parts = parts[:-1]
        return self.place(record_id, city=parts[0] if parts else "", country=country)[0]

    def entry_or_stub(self, name: str, rec: Record) -> tuple[str, float]:
        """Node id for an entry OFAC names, or for a placeholder if no entry matches."""
        target = self.resolve(name)
        if target:
            return f"ofac-{target[0]}", target[1]
        stub = Node(make_id("ofac-unresolved", normalize(name)), "Agent")
        stub.add("name", name)
        return self.emit(stub, rec.ent_num), 1.0

    # --- Records ------------------------------------------------------------

    def map(self, rec: Record) -> None:
        node = Node(rec.id, rec.schema)
        person = node.schema == "Person"
        node.add("name", rec.name)
        if person:
            node.add("alias", reorder_name(rec.name))
        node.add("source_url", ENTRY_URL.format(rec.ent_num))
        for alt_type, alt in rec.aliases:
            prop = "previous_name" if alt_type == "fka" else "alias"
            node.add(prop, alt)
            if person:
                node.add(prop, reorder_name(alt))
        for title in rec.titles():
            if person:
                self.position(rec, node, title, always=True)
            else:
                node.add("notes", f"Title: {title}")
        if node.schema == "Vessel":
            node.add("call_sign", rec.vessel["call_sign"])
            node.add("vessel_type", rec.vessel["vessel_type"])
            node.add("tonnage", rec.vessel["tonnage"])
            if rec.vessel["flag"]:
                flag_id, _ = self.country(rec.vessel["flag"], create=False)
                if flag_id:
                    self.link("REGISTERED_IN", rec.id, flag_id, rec.ent_num)
        if rec.vessel["owner"]:
            owner_id, confidence = self.entry_or_stub(rec.vessel["owner"], rec)
            self.link("OWNS", owner_id, rec.id, rec.ent_num, confidence=confidence)

        suggested: list[tuple[int, str]] = []
        for part in rec.remarks:
            self.remark(rec, node, _strip_remark(part), suggested)
        if node.schema == "Organization" and suggested:
            node.schema = min(suggested)[1]
        self.emit(node, rec.ent_num)

        for code in rec.programs:
            self.link("DESIGNATED_UNDER", rec.id, self.ofac_program(code), rec.ent_num)
        if node.schema not in ("Vessel", "Aircraft"):
            for street, city_state, country in rec.addresses:
                city, postal = split_city(city_state)
                full = ", ".join(p for p in (street, city_state, country) if p)
                place = self.address(rec.ent_num, street, city, postal=postal, country=country, full=full)
                if place:
                    self.link("HAS_ADDRESS", rec.id, place, rec.ent_num)

    def remark(self, rec: Record, node: Node, text: str, suggested: list[tuple[int, str]]) -> None:
        """Map one remark onto the node, or keep it as a note."""
        if not text:
            return
        person = node.schema == "Person"
        if text.lower().startswith(NOTE_PREFIXES):
            node.add("notes", text)
            return
        if m := AKA_RE.match(text):
            node.add("previous_name" if m.group(1).lower() == "f" else "alias", m.group(2).strip(" '\""))
            return
        if m := re.match(r"^DOB:?\s+(.+)$", text):
            dates = parse_dates(m.group(1))
            for date in dates:
                node.add("birth_date", date)
            if not dates:
                node.add("notes", text)
            return
        if m := re.match(r"^POB:?\s+(.+)$", text):
            place = self.birthplace(m.group(1), rec.ent_num) if person else None
            if place:
                self.link("BORN_IN", rec.id, place, rec.ent_num)
            else:
                node.add("notes", text)
            return
        if m := re.match(r"^(nationality|citizen)\s+(possibly\s+)?(.+)$", text, re.I):
            target, _ = self.country(m.group(3), create=False) if person else (None, None)
            if target:
                basis = "nationality" if m.group(1).lower() == "nationality" else "citizenship"
                self.link("NATIONAL_OF", rec.id, target, rec.ent_num,
                          confidence=0.5 if m.group(2) else 1.0, basis=basis)
            else:
                node.add("notes", text)
            return
        if m := re.match(r"^(?:Nationality of Registration|Registration Country)\s+(.+)$", text, re.I):
            target, _ = self.country(m.group(1), create=False)
            if target and not person:
                self.link("REGISTERED_IN", rec.id, target, rec.ent_num)
            else:
                node.add("notes", text)
            return
        if m := re.match(r"^Gender\s+(\w+)$", text):
            node.add("gender", m.group(1))
            return
        if m := LINKED_RE.match(text):
            target, confidence = self.entry_or_stub(m.group(1), rec)
            self.link("LINKED_TO", rec.id, target, rec.ent_num, confidence=confidence)
            return
        if (m := OPERATOR_RE.match(text)) and node.schema == "Aircraft":
            operator, confidence = self.entry_or_stub(m.group(1), rec)
            self.link("OPERATES", operator, rec.id, rec.ent_num, confidence=confidence)
            return
        if m := re.match(r"^(?:Vessel Year of Build|Aircraft Manufacture Date)\s+(.+)$", text):
            dates = parse_dates(m.group(1))
            if dates:
                node.add("build_date", dates[0])
            else:
                node.add("notes", text)
            return
        if m := re.match(r"^Organization Type:\s*(.+)$", text):
            node.add("org_type", m.group(1))
            if "terrorist" in m.group(1).lower():
                suggested.append((STATED_PRIORITY, "ArmedGroup"))
            return
        if m := re.match(r"^Organization Established Date\s+(.+)$", text):
            for date in parse_dates(m.group(1)):
                node.add("established_date", date)
            return
        if m := re.match(r"^Target Type\s+(.+)$", text):
            node.add("classification", m.group(1))
            if m.group(1) in TARGET_TYPES:
                suggested.append((STATED_PRIORITY, TARGET_TYPES[m.group(1)]))
            return
        if m := re.match(r"^Digital Currency Address\s*-\s*(\S+)\s+(\S+)$", text):
            currency, address = m.groups()
            wallet = Node(identifier_id("CryptoWallet", address), "CryptoWallet")
            wallet.add("currency", currency)
            wallet.add("address", address)
            self.emit(wallet, rec.ent_num)
            self.link("CONTROLS_WALLET", rec.id, wallet.id, rec.ent_num)
            return
        if m := re.match(r"^SWIFT/BIC\s+(\S+)$", text):
            node.add("swift_bic", m.group(1))
            suggested.append((SWIFT_PRIORITY, "FinancialInstitution"))
            return
        for pattern, schema in SELECTORS:
            if m := pattern.match(text):
                self.identifier(rec.id, schema, m.group(1), rec.ent_num)
                return
        if self.document_remark(rec, text, suggested):
            return
        rules = {"Vessel": VESSEL_RULES, "Aircraft": AIRCRAFT_RULES}.get(node.schema, ())
        for pattern, prop in rules:
            if m := pattern.match(text):
                node.add(prop, m.group(1))
                return
        if person and self.position(rec, node, text):
            return
        node.add("notes", text)
        self.unparsed[" ".join(text.split()[:2])] += 1

    def document_remark(self, rec: Record, text: str, suggested: list[tuple[int, str]]) -> bool:
        """Map a remark such as 'Passport X123 (Egypt) expires 01 Jan 2030'."""
        label = next(
            (label for label in DOCUMENT_LABELS
             if text.startswith(label) and len(text) > len(label)
             and (label.endswith("#") or text[len(label)] in " :")),
            None,
        )
        if label is None:
            return False
        m = DOC_RE.match(text[len(label):].strip(" :"))
        if not m:
            return False
        issuer = m.group("country")
        code = countries.lookup(issuer) if issuer else None
        issued, expires = (
            (parse_dates(m.group(group)) or [None])[0] if m.group(group) else None
            for group in ("issued", "expires")
        )
        self.document(rec.id, rec.ent_num, label, m.group("number").strip(), code, issued, expires,
                      note=f"Issued by: {issuer}" if issuer and not code else None)
        if label in COMPANY_DOCUMENTS:
            suggested.append((DOCUMENT_PRIORITY, "Company"))
        elif label in NONPROFIT_DOCUMENTS:
            suggested.append((DOCUMENT_PRIORITY, "NonProfit"))
        return True

    def position(self, rec: Record, node: Node, text: str, always: bool = False) -> bool:
        """Record a role such as 'Leader of X', linking to X when it is an entry.

        `always` is for OFAC's title field: it is a role even with no 'of X'.
        """
        position = position_of(text, strict=not always)
        if not (position or always):
            return False
        node.add("position", text)
        if position:
            role, org = position
            target = self.resolve(org)
            if target and self.records[target[0]].schema == "Organization":
                self.link("MEMBER_OF", rec.id, f"ofac-{target[0]}", rec.ent_num,
                          confidence=target[1], role=role)
        return True


def ingest(store: Store, directory: Path | str,
           programs: Iterable[str] | None = TERRORISM_PROGRAMS) -> dict:
    """Ingest an OFAC SDN export from `directory`. `programs=None` keeps every entry."""
    records = read_records(Path(directory))
    mapper = Mapper(records)
    selected = mapper.select(programs)
    for ent_num in sorted(selected, key=int):
        mapper.map(records[ent_num])
    with store.ingest(DATASET) as writer:
        writer.extra["entries_in_file"] = len(records)
        writer.extra["entries_selected"] = len(selected)
        writer.extra["programs"] = sorted(programs) if programs is not None else "all"
        writer.extra["unparsed_remarks"] = dict(mapper.unparsed.most_common(20))
        mapper.write(writer)
    return writer.report()


def fetch(directory: Path | str) -> list[tuple[str, int]]:
    """Download the current SDN export files. Returns (file name, size in bytes)."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    fetched = []
    for name in FILES:
        partial = directory / f"{name}.part"
        with urllib.request.urlopen(DOWNLOAD_URL.format(name), timeout=120) as response, \
                open(partial, "wb") as fh:
            shutil.copyfileobj(response, fh)
        partial.replace(directory / name)
        fetched.append((name, (directory / name).stat().st_size))
    return fetched
