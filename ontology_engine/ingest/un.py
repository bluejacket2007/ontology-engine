"""Ingest the UN Security Council Consolidated Sanctions List.

Reads the list's XML export. Unlike OFAC's CSV, it gives birth dates, places,
identity documents and addresses as separate fields. It also grades each
alias: "Low" quality aliases (common nicknames) become `weak_alias`, which is
shown but never used for matching.

Entries are selected by UN sanctions list. The default is the two terrorism
regimes: the ISIL (Da'esh) and Al-Qaida list and the Taliban list. The
narrative comments are kept as notes.
"""

from __future__ import annotations

import shutil
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from pathlib import Path

from .. import countries
from ..model import Dataset, Node
from ..names import normalize
from ..store import Store
from .builder import GraphBuilder

DATASET = Dataset(
    id="un_sc",
    title="UN Security Council Consolidated List",
    publisher="United Nations Security Council",
    url="https://main.un.org/securitycouncil/en/content/un-sc-consolidated-list",
    license="UN terms of use",
    reliability="A",
)
DOWNLOAD_URL = "https://scsanctions.un.org/resources/xml/en/consolidated.xml"
FILE = "consolidated.xml"
AUTHORITY = "UN Security Council"

TERRORISM_LISTS = frozenset({"Al-Qaida", "Taliban"})
LIST_TITLES = {
    "Al-Qaida": "ISIL (Da'esh) and Al-Qaida sanctions (resolution 1267)",
    "Taliban": "Taliban sanctions (resolution 1988)",
}
PREVIOUS_NAME_NOTES = ("previously listed as", "formerly listed as")
EMPTY = {"", "na", "n/a"}
NAME_PARTS = ("FIRST_NAME", "SECOND_NAME", "THIRD_NAME", "FOURTH_NAME")


def _text(element: ET.Element, path: str) -> str:
    """Text of a child element with whitespace collapsed, or '' if missing or 'na'."""
    found = element.find(path)
    text = " ".join((found.text or "").split()) if found is not None else ""
    return "" if text.lower() in EMPTY else text


def _values(element: ET.Element, tag: str) -> list[str]:
    values = (" ".join((v.text or "").split()) for v in element.findall(f"{tag}/VALUE"))
    return [v for v in values if v.lower() not in EMPTY]


def birth_dates(element: ET.Element) -> list[str]:
    """ISO dates from INDIVIDUAL_DATE_OF_BIRTH. Ranges of up to ten years become each year."""
    dates = []
    for dob in element.findall("INDIVIDUAL_DATE_OF_BIRTH"):
        if _text(dob, "TYPE_OF_DATE").upper() == "BETWEEN":
            first, last = _text(dob, "FROM_YEAR"), _text(dob, "TO_YEAR")
            if first.isdigit() and last.isdigit() and 0 <= int(last) - int(first) <= 10:
                dates.extend(str(year) for year in range(int(first), int(last) + 1))
            else:
                dates.extend(year for year in (first, last) if year)
        elif date := _text(dob, "DATE"):
            dates.append(date[:10])
        elif year := _text(dob, "YEAR"):
            dates.append(year)
    return dates


class Mapper(GraphBuilder):
    """Maps UN list entries to nodes and links, then writes them in one pass."""

    def un_program(self, code: str) -> str:
        title = f"UN {code}: {LIST_TITLES[code]}" if code in LIST_TITLES else f"UN {code} sanctions"
        return self.program(f"un-program-{normalize(code).replace(' ', '-')}", code, title, AUTHORITY)

    def individual(self, element: ET.Element) -> None:
        ref = self._ref(element)
        node = Node(f"un-{ref}", "Person")
        node.add("name", " ".join(filter(None, (_text(element, part) for part in NAME_PARTS))))
        for alias in element.findall("INDIVIDUAL_ALIAS"):
            name = _text(alias, "ALIAS_NAME")
            if not name:
                continue
            if _text(alias, "NOTE").lower().startswith(PREVIOUS_NAME_NOTES):
                node.add("previous_name", name)
            elif _text(alias, "QUALITY").lower() == "low":
                node.add("weak_alias", name)
            else:
                node.add("alias", name)
            # Some aliases come with the birth date used under that name.
            node.add("birth_date", _text(alias, "DATE_OF_BIRTH")[:10])
        for position in _values(element, "TITLE") + _values(element, "DESIGNATION"):
            node.add("position", position)
        node.add("gender", _text(element, "GENDER"))
        for date in birth_dates(element):
            node.add("birth_date", date)

        for nationality in _values(element, "NATIONALITY"):
            country, _ = self.country(nationality, create=False)
            if country:
                self.link("NATIONAL_OF", node.id, country, ref, basis="nationality")
            else:
                node.add("notes", f"Nationality: {nationality}")
        for pob in element.findall("INDIVIDUAL_PLACE_OF_BIRTH"):
            place, _ = self.place(ref, _text(pob, "CITY"), _text(pob, "STATE_PROVINCE"), _text(pob, "COUNTRY"))
            if place:
                self.link("BORN_IN", node.id, place, ref)
        for doc in element.findall("INDIVIDUAL_DOCUMENT"):
            self._document(node, ref, doc)
        for address in element.findall("INDIVIDUAL_ADDRESS"):
            self._address(node.id, ref, address)
        self._common(node, element, ref)

    def entity(self, element: ET.Element) -> None:
        ref = self._ref(element)
        node = Node(f"un-{ref}", "Organization")
        node.add("name", _text(element, "FIRST_NAME"))
        for alias in element.findall("ENTITY_ALIAS"):
            name = _text(alias, "ALIAS_NAME")
            previous = (_text(alias, "QUALITY").lower() == "f.k.a."
                        or _text(alias, "NOTE").lower().startswith(PREVIOUS_NAME_NOTES))
            node.add("previous_name" if previous else "alias", name)
        for address in element.findall("ENTITY_ADDRESS"):
            self._address(node.id, ref, address)
        self._common(node, element, ref)

    def _ref(self, element: ET.Element) -> str:
        return _text(element, "REFERENCE_NUMBER") or f"dataid-{_text(element, 'DATAID')}"

    def _common(self, node: Node, element: ET.Element, ref: str) -> None:
        node.add("alias", _text(element, "NAME_ORIGINAL_SCRIPT"))
        node.add("notes", _text(element, "COMMENTS1"))
        # Other sources cite UN entries by DATAID, e.g. OpenSanctions' unsc-112138.
        if dataid := _text(element, "DATAID"):
            node.add("external_id", f"unsc-{dataid}")
        interpol = _text(element, "INTERPOL_LINK")
        if "#" in interpol:  # a link to this person's notice, not the general page
            node.add("source_url", interpol)
        self.emit(node, ref)
        program = self.un_program(_text(element, "UN_LIST_TYPE"))
        self.link("DESIGNATED_UNDER", node.id, program, ref, valid_from=_text(element, "LISTED_ON")[:10] or None)

    def _address(self, owner: str, ref: str, address: ET.Element) -> None:
        place = self.address(
            ref,
            street=_text(address, "STREET"),
            city=_text(address, "CITY"),
            region=_text(address, "STATE_PROVINCE"),
            postal=_text(address, "ZIP_CODE"),
            country=_text(address, "COUNTRY"),
        )
        if place:
            self.link("HAS_ADDRESS", owner, place, ref, notes=_text(address, "NOTE") or None)

    def _document(self, node: Node, ref: str, doc: ET.Element) -> None:
        doc_type = _text(doc, "TYPE_OF_DOCUMENT") or _text(doc, "TYPE_OF_DOCUMENT2") or "Identity document"
        details = [_text(doc, "TYPE_OF_DOCUMENT2"), _text(doc, "NOTE")]
        if city := _text(doc, "CITY_OF_ISSUE"):
            details.append(f"issued in {city}")
        number = _text(doc, "NUMBER")
        if not number:
            node.add("notes", "Document without number: " + "; ".join(filter(None, [doc_type, *details])))
            return
        issuer = _text(doc, "ISSUING_COUNTRY") or _text(doc, "COUNTRY_OF_ISSUE")
        code = countries.lookup(issuer) if issuer else None
        if issuer and not code:
            details.append(f"Issued by: {issuer}")
        note = "; ".join(d for d in details if d and d != doc_type)
        self.document(node.id, ref, doc_type, number, code,
                      _text(doc, "DATE_OF_ISSUE")[:10] or None, _text(doc, "DATE_OF_EXPIRY")[:10] or None,
                      note=note or None)


def ingest(store: Store, path: Path | str, lists: Iterable[str] | None = TERRORISM_LISTS) -> dict:
    """Ingest the consolidated list XML at `path`. `lists=None` keeps every entry."""
    root = ET.parse(path).getroot()
    wanted = None if lists is None else {name.lower() for name in lists}
    mapper = Mapper()
    total = selected = 0
    for tag, build in (("INDIVIDUALS/INDIVIDUAL", mapper.individual), ("ENTITIES/ENTITY", mapper.entity)):
        for element in root.iterfind(tag):
            total += 1
            if wanted is None or _text(element, "UN_LIST_TYPE").lower() in wanted:
                selected += 1
                build(element)
    with store.ingest(DATASET) as writer:
        writer.extra["entries_in_file"] = total
        writer.extra["entries_selected"] = selected
        writer.extra["lists"] = sorted(lists) if lists is not None else "all"
        mapper.write(writer)
    return writer.report()


def fetch(directory: Path | str) -> tuple[Path, int]:
    """Download the current list. Returns the file path and its size in bytes."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    target, partial = directory / FILE, directory / f"{FILE}.part"
    with urllib.request.urlopen(DOWNLOAD_URL, timeout=180) as response, open(partial, "wb") as fh:
        shutil.copyfileobj(response, fh)
    partial.replace(target)
    return target, target.stat().st_size
