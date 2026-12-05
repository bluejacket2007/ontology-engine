"""Ingest OpenSanctions datasets from their FollowTheMoney (FtM) export.

India's lists reach us this way. OpenSanctions transcribes them from the
official sources daily:

    in_mha_banned    MHA: UAPA First Schedule terrorist organisations, Fourth
                     Schedule individual terrorists, section 3 unlawful associations
    in_nia_wanted    NIA Most Wanted, with the NIA case (RC number) each person
                     is wanted in
    in_nse_debarred  Entities debarred by SEBI and the stock exchanges, most
                     with a PAN
    in_sansad        Members of the Lok Sabha and Rajya Sabha, their terms of
                     office and close relatives: politically exposed persons

Any other OpenSanctions dataset loads too, with generic program names.

India-specific mapping:
- Tax numbers that are valid PANs become PAN nodes, and registration numbers
  that are CINs become CIN nodes, so a customer record with the same PAN is
  one hop from the listed entity.
- A record of unknown type ("LegalEntity") with a PAN takes the type its
  PAN's holder code gives: P is a person, C a company, and so on.
- Addresses become Address nodes inside the Indian state they name.
- NIA case numbers in the notes become CriminalCase nodes, so people
  wanted in the same case are connected.

Each record keeps OpenSanctions' ids for it (`external_id`), including the
ids of the same entity on other lists, such as ofac-9758. Matching uses them
as evidence; nothing merges until an analyst confirms.

OpenSanctions data is free for non-commercial use under CC BY-NC 4.0;
commercial use needs a licence from OpenSanctions.
"""

from __future__ import annotations

import json
import shutil
import urllib.request
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .. import countries, india
from ..model import Dataset, Node
from ..store import Store
from .builder import GraphBuilder

DOWNLOAD_URL = "https://data.opensanctions.org/datasets/latest/{name}/entities.ftm.json"
LICENSE = "CC BY-NC 4.0 (OpenSanctions); commercial use needs an OpenSanctions licence"
INDIA = ("in_mha_banned", "in_nia_wanted", "in_nse_debarred", "in_sansad")


@dataclass(frozen=True)
class Program:
    code: str
    title: str
    list_kind: str
    authority: str


@dataclass(frozen=True)
class Source:
    dataset: Dataset
    prefix: str  # node id prefix, e.g. "mha" gives mha-Q553191
    ftm_prefix: str = ""  # OpenSanctions' own prefix on this dataset's ids, dropped from ours
    country: str | None = None  # where the source is; Indian sources get Indian parsing
    # Lower-case text in a Sanction's program -> the program it means.
    programs: dict[str, Program] = field(default_factory=dict)
    # For lists whose records have no Sanction entities, such as a wanted list.
    implicit: Program | None = None


MHA = "Ministry of Home Affairs"
SOURCES = {
    "in_mha_banned": Source(
        Dataset(
            id="in_mha_banned",
            title="India MHA: UAPA terrorist organisations, individual terrorists and unlawful associations",
            publisher="Ministry of Home Affairs, Government of India (via OpenSanctions)",
            url="https://www.mha.gov.in/counter-terrorism-counter-radicalization-division",
            license=LICENSE,
            reliability="A",
        ),
        prefix="mha",
        ftm_prefix="in-mha-",
        country="in",
        programs={
            "first schedule": Program("UAPA-1", "UAPA First Schedule: terrorist organisations",
                                      "terrorist_designation", MHA),
            "fourth schedule": Program("UAPA-4", "UAPA Fourth Schedule: individual terrorists",
                                       "terrorist_designation", MHA),
            "section 3": Program("UAPA-S3", "UAPA section 3: unlawful associations",
                                 "unlawful_association", MHA),
        },
    ),
    "in_nia_wanted": Source(
        Dataset(
            id="in_nia_wanted",
            title="India NIA Most Wanted",
            publisher="National Investigation Agency (via OpenSanctions)",
            url="https://www.nia.gov.in/",
            license=LICENSE,
            reliability="A",
        ),
        prefix="nia",
        ftm_prefix="in-nia-",
        country="in",
        implicit=Program("NIA-WANTED", "NIA Most Wanted", "wanted", "National Investigation Agency"),
    ),
    "in_nse_debarred": Source(
        Dataset(
            id="in_nse_debarred",
            title="India: entities debarred by SEBI and the stock exchanges (NSE list)",
            publisher="National Stock Exchange of India (via OpenSanctions)",
            url="https://www.nseindia.com/regulations/member-sebi-debarred-entities",
            license=LICENSE,
            reliability="B",
        ),
        prefix="nse",
        ftm_prefix="in-nse-deb-",
        country="in",
    ),
    "in_sansad": Source(
        Dataset(
            id="in_sansad",
            title="India: Members of the Lok Sabha and Rajya Sabha, and their relatives",
            publisher="Parliament of India (via OpenSanctions)",
            url="https://sansad.in/",
            license=LICENSE,
            reliability="B",
        ),
        prefix="sansad",
        ftm_prefix="in-sansad-",
        country="in",
    ),
}
REFERENCE = Dataset(
    id="in_reference",
    title="India states and union territories (ISO 3166-2:IN and GST state codes)",
    publisher="Built in (india.py)",
    reliability="A",
)

AGENT_TYPES = {
    "Person": "Person",
    "Organization": "Organization",
    "Company": "Company",
    "PublicBody": "GovernmentBody",
    "LegalEntity": "Agent",
}
TOPIC_LABELS = {
    "role.pep": "politically exposed person",
    "role.rca": "relative or close associate of a PEP",
    "wanted": "wanted",
    "debarment": "debarred",
    "reg.warn": "regulatory warning",
    "sanction": "sanctioned",
    "crime.terror": "terrorism",
    "crime.fin": "financial crime",
}
GENDERS = {"male", "female", "other"}


def source_for(name: str) -> Source:
    """The configuration for an OpenSanctions dataset; generic for datasets not listed."""
    if name in SOURCES:
        return SOURCES[name]
    return Source(
        Dataset(id=name, title=f"OpenSanctions: {name}", publisher="OpenSanctions",
                url=f"https://www.opensanctions.org/datasets/{name}/", license=LICENSE, reliability="B"),
        prefix=name.replace("_", "-"),
    )


def _date(value: str) -> str | None:
    value = value.strip()[:10]
    return value or None


class Mapper(GraphBuilder):
    def __init__(self, source: Source, entities: dict[str, dict]):
        super().__init__()
        self.source = source
        self.entities = entities
        self.ids: dict[str, str] = {}  # FtM id -> node id
        self.unmapped: Counter[str] = Counter()
        self.inferred: Counter[str] = Counter()

    def node_id(self, ftm_id: str) -> str:
        return f"{self.source.prefix}-{ftm_id.removeprefix(self.source.ftm_prefix)}"

    # --- Things -------------------------------------------------------------

    def thing(self, entity: dict) -> None:
        schema, props, ftm_id = entity["schema"], entity["properties"], entity["id"]
        values = lambda prop: [v for v in props.get(prop, []) if v and v.strip()]  # noqa: E731
        if schema == "Position":
            node = Node(self.node_id(ftm_id), "Position")
            for name in values("name"):
                node.add("name", name)
            for code in values("country"):
                node.add("country", code)
            self.ids[ftm_id] = self.emit(node, ftm_id)
            return
        if schema == "Address":
            text = ", ".join(values("full") or values("street") + values("city"))
            if text:
                self.ids[ftm_id] = self._address(text, values("country"), ftm_id)
            return
        if schema not in AGENT_TYPES:
            return

        node_type = AGENT_TYPES[schema]
        pans = []
        for number in values("taxNumber"):
            try:
                pans.append(india.parse_pan(number))
            except ValueError:
                pass
        if node_type == "Agent" and pans and pans[0].entity_type:
            node_type = pans[0].entity_type
            self.inferred[node_type] += 1

        node = Node(self.node_id(ftm_id), node_type)
        for prop, target in (("name", "name"), ("alias", "alias"), ("weakAlias", "weak_alias"),
                             ("previousName", "previous_name"), ("abbreviation", "alias"),
                             ("notes", "notes"), ("sourceUrl", "source_url")):
            for value in values(prop):
                node.add(target, value)
        if not node.props.get("name"):
            full = " ".join(values("firstName") + values("lastName"))
            node.add("name", full or ftm_id)
        node.add("external_id", f"opensanctions:{ftm_id}")
        for referent in entity.get("referents", []):
            node.add("external_id", referent)
        for topic in values("topics"):
            node.add("classification", TOPIC_LABELS.get(topic, topic))
        if pans and schema == "LegalEntity":
            node.add("classification", f"type from PAN holder code ({pans[0].holder_type})")

        if node_type == "Person":
            for value in values("birthDate"):
                node.add("birth_date", _date(value))
            for value in values("deathDate"):
                node.add("death_date", _date(value))
            for value in values("gender"):
                if value.lower() in GENDERS:
                    node.add("gender", value.lower())
            for prop, target in (("position", "position"), ("fatherName", "father_name"),
                                 ("birthPlace", "birth_place"), ("political", "political_party")):
                for value in values(prop):
                    node.add(target, value)
            for prop in ("nationality", "citizenship"):
                for code in values(prop):
                    country = self._country(code)
                    if country:
                        self.link("NATIONAL_OF", node.id, country, ftm_id, basis=prop)
        elif node_type != "Agent":
            for value in values("incorporationDate"):
                node.add("established_date", _date(value))
            for value in values("dissolutionDate"):
                node.add("dissolved_date", _date(value))
        self.ids[ftm_id] = self.emit(node, ftm_id)

        if node_type not in ("Person", "Agent"):
            for code in values("jurisdiction"):
                country = self._country(code)
                if country:
                    self.link("REGISTERED_IN", node.id, country, ftm_id)
        for pan in pans:
            self.pan(node.id, pan.value, ftm_id)
        for number in values("taxNumber"):
            if not any(number.strip().upper() == p.value for p in pans):
                self.document(node.id, ftm_id, "Tax number", number, self.source.country)
        for number in values("registrationNumber"):
            try:
                self.cin(node.id, number, ftm_id)
            except ValueError:
                self.document(node.id, ftm_id, "Registration number", number, self.source.country)
        for number in values("idNumber"):
            self.document(node.id, ftm_id, "National ID", number, self.source.country)
        for number in values("passportNumber"):
            self.document(node.id, ftm_id, "Passport", number, None)
        for value in values("email"):
            self.identifier(node.id, "Email", value.lower(), ftm_id)
        for value in values("phone"):
            self.phone(node.id, value, ftm_id, self.source.country)
        for value in values("website"):
            self.identifier(node.id, "Website", value, ftm_id)
        for text in values("address"):
            self.link("HAS_ADDRESS", node.id, self._address(text, values("country"), ftm_id), ftm_id)

        cases = [case for note in values("notes") for case in india.find_nia_cases(note)]
        status = (values("status") or ["wanted" if self.source.implicit else ""])[0].lower() or None
        for case in cases:
            self.link("ACCUSED_IN", node.id, self._nia_case(case), ftm_id, status=status)
        if self.source.implicit:
            program = self._program(self.source.implicit)
            self.link("DESIGNATED_UNDER", node.id, program, ftm_id)

    def _country(self, code: str) -> str | None:
        name = countries.COUNTRIES.get(code.lower())
        return self.country(name, create=False)[0] if name else None

    def _address(self, text: str, codes: list[str], record_id: str) -> str:
        if self.source.country == "in" or "in" in codes:
            return self.indian_address(text, record_id)
        country = countries.COUNTRIES.get(codes[0].lower(), "") if codes else ""
        return self.address(record_id, street=text, country=country, full=text)

    def _nia_case(self, case: india.NiaCase) -> str:
        node = Node(f"nia-case-{case.number.replace('/', '-').lower()}", "CriminalCase")
        node.add("case_number", case.number)
        node.add("name", f"NIA case {case.number}")
        node.add("agency", "National Investigation Agency")
        node.add("branch", case.branch)
        node.add("date", case.year)
        return self.emit(node, case.number)

    def _program(self, program: Program) -> str:
        node_id = f"{self.source.prefix}-program-{program.code.lower()}"
        return self.program(node_id, program.code, program.title, program.authority,
                            program.list_kind, self.source.country)

    # --- Relationships ------------------------------------------------------

    def interval(self, entity: dict) -> None:
        schema, props, ftm_id = entity["schema"], entity["properties"], entity["id"]
        first = lambda prop: next((v for v in props.get(prop, []) if v), None)  # noqa: E731
        end = lambda prop: self.ids.get(first(prop) or "")  # noqa: E731
        start, stop = _date(first("startDate") or first("date") or ""), _date(first("endDate") or "")

        if schema == "Sanction":
            target = end("entity")
            if not target:
                return
            program = self._program(self._sanction_program(props, first("entity")))
            notes = "; ".join(v for v in props.get("description", []) + props.get("duration", []) + props.get("reason", []) if v)
            # Keyed by the sanction, so repeated listings keep their own dates.
            self.link("DESIGNATED_UNDER", target, program, ftm_id, valid_from=start, valid_to=stop,
                      key=ftm_id, notes=notes or None)
        elif schema == "Occupancy":
            if (holder := end("holder")) and (post := end("post")):
                # One link per term of office.
                self.link("HOLDS_POSITION", holder, post, ftm_id, valid_from=start, valid_to=stop,
                          key=ftm_id, status=first("status"))
        elif schema == "Family":
            if (person := end("person")) and (relative := end("relative")):
                # FAMILY_OF is symmetric, so say which way the relationship runs.
                relation = first("relationship")
                note = None
                if relation:
                    names = {i: self.nodes[i][0].first("name") for i in (person, relative)}
                    note = f"{names[relative]} is the {relation} of {names[person]}"
                self.link("FAMILY_OF", person, relative, ftm_id, relation=relation, notes=note)
        elif schema == "Associate":
            if (person := end("person")) and (associate := end("associate")):
                self.link("ASSOCIATE_OF", person, associate, ftm_id)
        elif schema == "Membership":
            if (member := end("member")) and (org := end("organization")):
                self.link("MEMBER_OF", member, org, ftm_id, valid_from=start, valid_to=stop, role=first("role"))
        elif schema == "Directorship":
            if (director := end("director")) and (org := end("organization")):
                self.link("DIRECTOR_OF", director, org, ftm_id, valid_from=start, valid_to=stop,
                          role=first("role"))
        elif schema == "Ownership":
            if (owner := end("owner")) and (asset := end("asset")):
                self.link("OWNS", owner, asset, ftm_id, valid_from=start, valid_to=stop,
                          percentage=first("percentage"))
        elif schema == "UnknownLink":
            if (subject := end("subject")) and (obj := end("object")):
                self.link("LINKED_TO", subject, obj, ftm_id, notes=first("role"))
        else:
            self.unmapped[schema] += 1

    def _sanction_program(self, props: dict, entity_ftm_id: str | None) -> Program:
        text = " ".join(props.get("program", [])).lower()
        for needle, program in self.source.programs.items():
            if needle in text:
                return program
        authority = next(iter(props.get("authority", [])), "") or self.source.dataset.publisher
        if self.source.dataset.id == "in_nse_debarred":
            topics = self.entities.get(entity_ftm_id or "", {}).get("properties", {}).get("topics", [])
            if "debarment" in topics:
                return Program("NSE-DEBARRED", "SEBI/NSE debarred entities", "debarment", authority)
            return Program("NSE-WARNED", "SEBI/NSE regulatory actions and warnings", "regulatory_warning", authority)
        title = next(iter(props.get("program", [])), "") or f"{authority} list"
        code = next(iter(props.get("programId", [])), "") or title[:40]
        return Program(code, title, "sanctions", authority)


def read(path: Path | str) -> dict[str, dict]:
    with open(path, encoding="utf-8") as fh:
        return {entity["id"]: entity for entity in (json.loads(line) for line in fh if line.strip())}


THING_SCHEMAS = set(AGENT_TYPES) | {"Position", "Address"}


def ingest(store: Store, name: str, path: Path | str) -> dict:
    """Ingest one OpenSanctions dataset's entities.ftm.json."""
    source = source_for(name)
    entities = read(path)
    mapper = Mapper(source, entities)
    for entity in entities.values():
        if entity["schema"] in THING_SCHEMAS:
            mapper.thing(entity)
    for entity in entities.values():
        if entity["schema"] not in THING_SCHEMAS:
            mapper.interval(entity)
    with store.ingest(source.dataset) as writer:
        writer.extra["entries_in_file"] = len(entities)
        writer.extra["entries_selected"] = sum(1 for e in entities.values() if e.get("target"))
        writer.extra["types_inferred_from_pan"] = dict(mapper.inferred)
        writer.extra["unmapped_schemas"] = dict(mapper.unmapped)
        mapper.write(writer)
    return writer.report()


def ingest_reference(store: Store) -> dict:
    """Write every Indian state and union territory, so they exist before any source names them."""
    builder = GraphBuilder()
    for state in india.STATES:
        builder.state(state)
    with store.ingest(REFERENCE) as writer:
        builder.write(writer)
    return writer.report()


def fetch(directory: Path | str, names: Iterable[str]) -> list[tuple[Path, int]]:
    """Download datasets' current FtM exports. Returns each file and its size in bytes."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    done = []
    for name in names:
        target, partial = directory / f"{name}.ftm.json", directory / f"{name}.ftm.json.part"
        request = urllib.request.Request(DOWNLOAD_URL.format(name=name),
                                         headers={"User-Agent": "ontology-engine"})
        with urllib.request.urlopen(request, timeout=300) as response, open(partial, "wb") as fh:
            shutil.copyfileobj(response, fh)
        partial.replace(target)
        done.append((target, target.stat().st_size))
    return done
