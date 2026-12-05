"""Load a CSV file through a declarative mapping: a bank's customer file, its
transactions, an STR register, or any other table, without writing an importer.

This is the engine's version of Foundry's backing datasources and data
expectations. A mapping (a YAML file) says:
- which dataset the rows belong to, and whether each file restates the whole
  dataset (a snapshot, like a customer master) or only adds to it (incremental,
  like a month of transactions);
- what objects each row describes, and their properties, identifiers and links;
- the checks a file must pass before anything is written.

Every row goes through the same validation as everything else: PAN formats,
GSTIN and Aadhaar check digits, property types and allowed link ends. A row
that cannot be used is rejected and counted, with its line number. If the file
fails a check (too many rejected rows, a duplicate key, a snapshot much
smaller than the last one), nothing is written and the failed run is logged.

Lineage: each run's report records the file's and the mapping's SHA-256, who
ran it and every check's result. Each statement records its row's record id,
and its last_seen time is its run's start time, so any fact traces back to the
run, file and row it came from (see lineage.py).

Mapping format (complete examples in examples/demo_bank/):

    dataset:      id, title, snapshot (true or false); optional publisher,
                  url, license, reliability (A to F), and markings (e.g. [kyc]):
                  only users holding them all see the dataset (security.py)
    file:         delimiter (default ","), encoding (default utf-8-sig)
    record_id:    template for each row's record id, e.g. "cust {customer_id}"
                  (default "<file name>:<line>")
    required:     columns that must not be empty; rows missing one are rejected
    objects:      what each row describes, by name. Each is one of:
      a record:     id: "demobank-cust-{customer_id}"   (template; its columns must be filled)
                    type: Person, or {column: constitution, map: {Individual: Person, ...}}
                    type_from_pan: pan      (column; the PAN's holder code gives the type
                                             when `type` gives none)
                    properties: {name: full_name, birth_date: {column: dob, date: "%d-%m-%Y"}}
                    identifiers: {pan: pan, phone: [mobile, alt_mobile],
                                  bank_account: {column: account_no, ifsc: ifsc}}
                    address: address        (Indian free-text address)
      an identifier: identifier: bank_account | bank_branch | upi | pan | gstin | cin
                                 | aadhaar | phone | email
                    value: column           (ifsc: column, for a bank account)
      a reference:  ref: "demobank-cust-{customer_id}"  (an object already in the
                    database, e.g. from another mapped file; type: optional, for checks)
                  Each may say required: false. A required object that cannot be
                  built rejects its row; an optional one is left out.
    links:        - type: TRANSFERRED_TO, from: NAME (or a list: the first one
                    built), to: NAME, key: template, valid_from: value,
                    valid_to: value, confidence: number or value,
                    properties: {amount: amount, channel: {column: mode, map: {...}}}
                  A link is left out when either end was not built, or,
                  with required: true, its row is rejected.
    expectations: min_rows (default 1), unique: [columns], max_rejected_rows
                  (default 1%), max_invalid_values, max_unresolved_refs,
                  max_shrink (snapshots only; default 50%). Limits are a count
                  (3) or a share of the rows read ("2%"); null turns a default off.

A value is a column name ("pan"), a template with column names in braces
("{first_name} {last_name}"), or a mapping with one of column, template or
value (a fixed value, e.g. {value: INR}), plus any of:
    map: {M: male, F: female}   translate values (case-insensitive); unmapped
                                values are invalid unless there is a default
    default: x                  used when the cell is empty or unmapped
    date: "%d/%m/%Y"            parse dates (or a list of formats) to ISO 8601
    split: ";"                  several values in one cell

In id and ref templates, characters other than letters, digits, ".", "_" and
"-" become "-", so ids are safe in URLs. Templates may use {_row} (the line
number) and {_file} (the file name).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import yaml

from .. import actions, india, security
from ..model import Dataset, Link, Node, identifier_id
from ..schema import EMAIL_RE, Ontology, Property, SchemaError
from ..store import CURRENT, SCHEMA_PROP, Store, now
from .builder import GraphBuilder

TEMPLATE = re.compile(r"\{([^{}]+)\}")
ID_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
DATASET_ID = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
NAME = re.compile(r"^[a-z][a-z0-9_]*$")
SPECIAL_COLUMNS = ("_row", "_file")
RESERVED_DATASETS = {"analyst", "resolutions"}
LOAD_ROLE = "supervisor"
SAMPLES = 20

# The node type each identifier kind builds.
IDENTIFIER_TYPES = {
    "pan": "PAN", "gstin": "GSTIN", "cin": "CIN", "aadhaar": "Aadhaar", "upi": "UpiId",
    "phone": "Phone", "email": "Email", "bank_account": "BankAccount", "bank_branch": "BankBranch",
}
# Kinds a record can hold (a branch is not something a customer holds).
HELD_KINDS = set(IDENTIFIER_TYPES) - {"bank_branch"}

DEFAULT_EXPECTATIONS = {"min_rows": 1, "max_rejected_rows": "1%"}
SNAPSHOT_EXPECTATIONS = {"max_shrink": "50%"}
EXPECTATIONS = ("min_rows", "unique", "max_rejected_rows", "max_invalid_values", "max_unresolved_refs", "max_shrink")

VALUE_KEYS = {"column", "template", "value", "map", "default", "date", "split"}
TOP_KEYS = {"version", "description", "dataset", "file", "record_id", "required", "objects", "links", "expectations"}
DATASET_KEYS = {"id", "title", "publisher", "url", "license", "reliability", "snapshot", "markings"}
FILE_KEYS = {"delimiter", "encoding"}
RECORD_KEYS = {"id", "type", "type_from_pan", "properties", "identifiers", "address", "required"}
IDENTIFIER_KEYS = {"identifier", "value", "ifsc", "required"}
REF_KEYS = {"ref", "type", "required"}
LINK_KEYS = {"type", "from", "to", "key", "valid_from", "valid_to", "confidence", "properties", "required"}


class MappingError(ValueError):
    """A mapping that cannot be used, or a load that is not allowed, with every reason why."""

    def __init__(self, message: str, problems: list[str] | None = None):
        super().__init__(message)
        self.problems = problems or []

    def __str__(self) -> str:
        text = super().__str__()
        return f"{text}:\n  " + "\n  ".join(self.problems) if self.problems else text


# --- Values -------------------------------------------------------------------------

def _columns_in(template: str) -> list[str]:
    return [name.strip() for name in TEMPLATE.findall(template)]


def render(template: str, row: dict[str, str], strict: bool = True, safe: bool = False) -> str | None:
    """Fill a template's {column}s from a row.

    Strict (for ids and keys): None if any column is empty. Otherwise None only
    if all are. `safe` makes each value safe inside an id.
    """
    missing = False
    filled = False

    def fill(match: re.Match) -> str:
        nonlocal missing, filled
        text = row.get(match.group(1).strip(), "")
        if not text:
            missing = True
            return ""
        filled = True
        return ID_UNSAFE.sub("-", text).strip("-") if safe else text

    text = " ".join(TEMPLATE.sub(fill, template).split())
    if (strict and missing) or not filled:
        return None
    return text


def _date_format(fmt: str) -> tuple[str, int]:
    """A strptime format and how many ISO date parts (year, month, day) it gives."""
    if "%d" in fmt:
        return fmt, 3
    if re.search(r"%[mbB]", fmt):
        return fmt, 2
    return fmt, 1


@dataclass(frozen=True)
class Value:
    """Where a value comes from in a row, and how to clean it."""

    column: str | None = None
    template: str | None = None
    literal: str | None = None
    mapping: dict[str, str | None] | None = field(default=None, compare=False, hash=False)
    default: str | None = None
    dates: tuple[str, ...] = ()
    split: str | None = None

    def columns(self) -> list[str]:
        if self.column:
            return [self.column]
        if self.template:
            return _columns_in(self.template)
        return []

    @property
    def label(self) -> str:
        return self.column or self.template or repr(self.literal)

    def values(self, row: dict[str, str]) -> tuple[list[str], list[str]]:
        """(clean values, problems with values that could not be used)."""
        if self.literal is not None:
            texts = [self.literal]
        elif self.column:
            texts = [row.get(self.column, "")]
        else:
            texts = [render(self.template, row, strict=False) or ""]
        if self.split:
            texts = [part for text in texts for part in text.split(self.split)]
        texts = [text.strip() for text in texts if text and text.strip()]
        if not texts:
            return ([self.default] if self.default is not None else []), []
        found, problems = [], []
        for text in texts:
            if self.mapping is not None:
                key = text.lower()
                if key in self.mapping:
                    text = self.mapping[key]
                    if text is None:
                        continue
                elif self.default is not None:
                    text = self.default
                else:
                    problems.append(f"{text!r} is not one of {', '.join(sorted(self.mapping))}")
                    continue
            if self.dates:
                parsed = self._date(text)
                if parsed is None:
                    problems.append(f"{text!r} is not a date like {' or '.join(self.dates)}")
                    continue
                text = parsed
            if text not in found:
                found.append(text)
        return found, problems

    def first(self, row: dict[str, str]) -> tuple[str | None, list[str]]:
        found, problems = self.values(row)
        return (found[0] if found else None), problems

    def _date(self, text: str) -> str | None:
        for raw in self.dates:
            fmt, parts = _date_format(raw)
            try:
                parsed = datetime.strptime(text, fmt).date()
            except ValueError:
                continue
            return parsed.isoformat()[: (4, 7, 10)[parts - 1]]
        return None


def _value(raw: object, where: str, problems: list[str]) -> Value | None:
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            problems.append(f"{where}: empty")
            return None
        return Value(template=raw) if TEMPLATE.search(raw) else Value(column=raw)
    if not isinstance(raw, dict):
        problems.append(f"{where}: expected a column name, a template or a mapping, not {raw!r} "
                        f"(for a fixed value write {{value: {raw}}})")
        return None
    unknown = set(raw) - VALUE_KEYS
    if unknown:
        problems.append(f"{where}: unknown key(s) {', '.join(sorted(map(str, unknown)))}")
    sources = [k for k in ("column", "template", "value") if k in raw]
    if len(sources) != 1:
        problems.append(f"{where}: needs exactly one of column, template or value")
        return None
    mapping = None
    if "map" in raw:
        if not isinstance(raw["map"], dict):
            problems.append(f"{where}.map: expected a mapping of source value to value")
        else:
            mapping = {}
            for key, target in raw["map"].items():
                if isinstance(key, bool) or isinstance(target, bool):
                    problems.append(f"{where}.map: quote {key!r}: {target!r} (YAML reads yes, no, on and off "
                                    "as true or false)")
                    continue
                mapping[str(key).strip().lower()] = None if target is None else str(target)
    dates = raw.get("date", ())
    dates = (dates,) if isinstance(dates, str) else tuple(dates or ())
    for fmt in dates:
        if "%" not in str(fmt):
            problems.append(f"{where}.date: {fmt!r} is not a date format, e.g. \"%d/%m/%Y\"")
            continue
        try:
            datetime(2001, 2, 3).strftime(fmt)
        except ValueError:
            problems.append(f"{where}.date: {fmt!r} is not a date format")
    default = raw.get("default")
    return Value(
        column=str(raw["column"]).strip() if "column" in raw else None,
        template=str(raw["template"]) if "template" in raw else None,
        literal=str(raw["value"]) if "value" in raw else None,
        mapping=mapping,
        default=None if default is None else str(default),
        dates=dates,
        split=str(raw["split"]) if raw.get("split") else None,
    )


def _values(raw: object, where: str, problems: list[str]) -> list[Value]:
    """One value, or a list of them (e.g. two phone columns)."""
    if not isinstance(raw, list):
        value = _value(raw, where, problems)
        return [value] if value else []
    found = []
    for i, item in enumerate(raw):
        if value := _value(item, f"{where}[{i}]", problems):
            found.append(value)
    return found


# --- The mapping --------------------------------------------------------------------

@dataclass(frozen=True)
class Limit:
    text: str
    count: int | None = None
    percent: float | None = None

    @classmethod
    def parse(cls, raw: object) -> Limit:
        text = str(raw).strip()
        if text.endswith("%"):
            percent = float(text[:-1])
            if not 0 <= percent <= 100:
                raise ValueError(f"{text} is not between 0% and 100%")
            return cls(text, percent=percent)
        if isinstance(raw, bool) or not re.fullmatch(r"\d+", text):
            raise ValueError(f"{raw!r} is not a count or a percentage")
        return cls(text, count=int(text))

    def allows(self, observed: int, total: int) -> bool:
        if self.count is not None:
            return observed <= self.count
        return observed <= math.floor(total * self.percent / 100 + 1e-9)


@dataclass
class ObjectSpec:
    name: str
    kind: str  # "record", "identifier" or "ref"
    required: bool = True
    id: str | None = None
    type: Value | None = None
    type_from_pan: str | None = None
    properties: dict[str, list[Value]] = field(default_factory=dict)
    identifiers: list[tuple[str, Value, Value | None]] = field(default_factory=list)
    address: list[Value] = field(default_factory=list)
    identifier: str | None = None
    value: Value | None = None
    ifsc: Value | None = None
    ref: str | None = None
    ref_type: str | None = None

    def possible_types(self) -> set[str] | None:
        """The types this object can have, or None if only the data says."""
        if self.kind == "identifier":
            return {IDENTIFIER_TYPES[self.identifier]}
        if self.kind == "ref":
            return {self.ref_type} if self.ref_type else None
        if self.type is None:
            return None
        if self.type.literal is not None:
            return {self.type.literal}
        if self.type.mapping is not None:
            found = {t for t in self.type.mapping.values() if t}
            if self.type.default:
                found.add(self.type.default)
            return found
        return None

    def columns(self) -> list[str]:
        found = []
        for template in (self.id, self.ref):
            if template:
                found += _columns_in(template)
        if self.type_from_pan:
            found.append(self.type_from_pan)
        values = [self.type, self.value, self.ifsc, *self.address]
        values += [v for vs in self.properties.values() for v in vs]
        values += [v for _, v, ifsc in self.identifiers for v in (v, ifsc)]
        return found + [c for v in values if v for c in v.columns()]


@dataclass
class LinkSpec:
    type: str
    sources: tuple[str, ...]
    targets: tuple[str, ...]
    key: str | None = None
    valid_from: Value | None = None
    valid_to: Value | None = None
    confidence: float = 1.0
    confidence_value: Value | None = None
    properties: dict[str, list[Value]] = field(default_factory=dict)
    required: bool = False

    def columns(self) -> list[str]:
        found = _columns_in(self.key) if self.key else []
        values = [self.valid_from, self.valid_to, self.confidence_value]
        values += [v for vs in self.properties.values() for v in vs]
        return found + [c for v in values if v for c in v.columns()]


@dataclass
class Mapping:
    path: Path
    sha256: str
    version: str
    dataset: Dataset
    delimiter: str
    encoding: str
    record_id: str | None
    required: tuple[str, ...]
    objects: dict[str, ObjectSpec]
    links: list[LinkSpec]
    expectations: dict[str, object]
    markings: tuple[str, ...] = ()

    @classmethod
    def load(cls, path: Path | str, ontology: Ontology) -> Mapping:
        path = Path(path)
        data = path.read_bytes()
        try:
            spec = yaml.safe_load(data.decode("utf-8-sig"))
        except yaml.YAMLError as exc:
            raise MappingError(f"{path.name} is not valid YAML", [str(exc)]) from None
        return cls.parse(spec, ontology, path, hashlib.sha256(data).hexdigest())

    @classmethod
    def parse(cls, spec: object, ontology: Ontology, path: Path = Path("<mapping>"),
              sha256: str = "") -> Mapping:
        problems: list[str] = []
        if not isinstance(spec, dict):
            raise MappingError(f"{path.name}: expected a mapping at the top level")
        _unknown(spec, TOP_KEYS, "", problems)
        dataset = _dataset(spec.get("dataset"), problems)
        file_spec = spec.get("file") or {}
        _unknown(file_spec, FILE_KEYS, "file", problems)
        delimiter = str(file_spec.get("delimiter", ","))
        if len(delimiter) != 1:
            problems.append(f"file.delimiter: one character, not {delimiter!r}")
        encoding = str(file_spec.get("encoding", "utf-8-sig"))
        try:
            "".encode(encoding)
        except LookupError:
            problems.append(f"file.encoding: unknown encoding {encoding!r}")
        record_id = spec.get("record_id")
        if record_id is not None and not _columns_in(str(record_id)):
            problems.append("record_id: a template with at least one {column}")
        required = spec.get("required") or []
        if not isinstance(required, list):
            problems.append("required: a list of column names")
            required = []

        objects: dict[str, ObjectSpec] = {}
        raw_objects = spec.get("objects")
        if not isinstance(raw_objects, dict) or not raw_objects:
            problems.append("objects: at least one object")
            raw_objects = {}
        for name, raw in raw_objects.items():
            obj = _object(str(name), raw, ontology, problems)
            if obj:
                objects[obj.name] = obj

        links = []
        for i, raw in enumerate(spec.get("links") or []):
            link = _link(i, raw, objects, ontology, problems)
            if link:
                links.append(link)

        expectations = dict(spec.get("expectations") or {})
        for key, raw in expectations.items():
            if key not in EXPECTATIONS:
                problems.append(f"expectations: unknown check {key!r}; checks are {', '.join(EXPECTATIONS)}")
            elif key == "unique":
                if not (isinstance(raw, list) and raw):
                    problems.append("expectations.unique: a list of columns")
            elif key == "min_rows":
                if not isinstance(raw, int) or isinstance(raw, bool) or raw < 0:
                    problems.append("expectations.min_rows: a number of rows")
            elif raw is not None:
                try:
                    Limit.parse(raw)
                except ValueError as exc:
                    problems.append(f"expectations.{key}: {exc}")
        if "max_shrink" in expectations and dataset and not dataset.snapshot:
            problems.append("expectations.max_shrink: only for snapshot datasets")

        # Aadhaar numbers reach the store only as a keyed hash, so an Aadhaar
        # column may feed nothing else: no id, key, record id or property.
        aadhaar = _aadhaar_columns(objects)
        uses = [("record_id", _columns_in(str(record_id or "")))]
        for obj in objects.values():
            columns = list(obj.columns())
            for value in ([obj.value] if obj.identifier == "aadhaar" and obj.value else []) + \
                    [v for kind, v, _ in obj.identifiers if kind == "aadhaar"]:
                for column in value.columns():
                    columns.remove(column)
            uses.append((f"objects.{obj.name}", columns))
        uses += [(f"links[{i}] ({link.type})", link.columns()) for i, link in enumerate(links)]
        for where, columns in uses:
            used = sorted(set(columns) & aadhaar)
            if used:
                problems.append(f"{where}: {', '.join(used)} holds Aadhaar numbers, which are stored only as a "
                                "keyed hash; it can feed only the Aadhaar identifier")

        markings = (spec.get("dataset") or {}).get("markings") or [] if isinstance(spec.get("dataset"), dict) else []
        if not isinstance(markings, list) or not all(isinstance(m, str) for m in markings):
            problems.append("dataset.markings: a list of marking names, e.g. [kyc]")
            markings = []
        if problems or dataset is None:
            raise MappingError(f"{path.name} is not a valid mapping", problems)
        return cls(path, sha256, str(spec.get("version", "")), dataset, delimiter, encoding,
                   None if record_id is None else str(record_id), tuple(str(c) for c in required),
                   objects, links, expectations, tuple(sorted(set(markings))))

    def columns(self) -> set[str]:
        """Every column the mapping reads."""
        found = set(self.required)
        if self.record_id:
            found.update(_columns_in(self.record_id))
        for obj in self.objects.values():
            found.update(obj.columns())
        for link in self.links:
            found.update(link.columns())
        found.update(str(c) for c in self.expectations.get("unique") or ())
        return found - set(SPECIAL_COLUMNS)

    def aadhaar_columns(self) -> set[str]:
        return _aadhaar_columns(self.objects)

    def checks(self) -> dict[str, object]:
        """The expectations in force: defaults, then the mapping's own."""
        found = dict(DEFAULT_EXPECTATIONS)
        if self.dataset.snapshot:
            found.update(SNAPSHOT_EXPECTATIONS)
        found.update(self.expectations)
        return {k: v for k, v in found.items() if v is not None}


def _aadhaar_columns(objects: dict[str, ObjectSpec]) -> set[str]:
    """Columns the mapping reads Aadhaar numbers from."""
    found = set()
    for obj in objects.values():
        if obj.identifier == "aadhaar" and obj.value:
            found.update(obj.value.columns())
        for kind, value, _ in obj.identifiers:
            if kind == "aadhaar":
                found.update(value.columns())
    return found


def _masked(column: str, value: str, aadhaar: set[str]) -> str:
    digits = re.sub(r"\D", "", value)
    return f"XXXX XXXX {digits[-4:]}" if column in aadhaar and value else value


def _unknown(spec: object, allowed: set[str], where: str, problems: list[str]) -> None:
    if isinstance(spec, dict):
        unknown = set(map(str, spec)) - allowed
        if unknown:
            problems.append(f"{where or 'top level'}: unknown key(s) {', '.join(sorted(unknown))}; "
                            f"allowed: {', '.join(sorted(allowed))}")
    elif spec is not None:
        problems.append(f"{where}: expected a mapping")


def _dataset(raw: object, problems: list[str]) -> Dataset | None:
    if not isinstance(raw, dict):
        problems.append("dataset: needs id, title and snapshot")
        return None
    _unknown(raw, DATASET_KEYS, "dataset", problems)
    dataset_id = str(raw.get("id", ""))
    ok = True
    if not DATASET_ID.match(dataset_id):
        problems.append(f"dataset.id: lower-case letters, digits and _, starting with a letter, not {dataset_id!r}")
        ok = False
    elif dataset_id in RESERVED_DATASETS:
        problems.append(f"dataset.id: {dataset_id} is reserved for the engine")
        ok = False
    if not raw.get("title"):
        problems.append("dataset.title: required")
        ok = False
    if not isinstance(raw.get("snapshot"), bool):
        problems.append("dataset.snapshot: true if each file restates the whole dataset (a customer master), "
                        "false if each file only adds to it (a month of transactions)")
        ok = False
    reliability = str(raw.get("reliability", "F")).upper()
    if reliability not in "ABCDEF" or len(reliability) != 1:
        problems.append(f"dataset.reliability: a grade from A to F, not {reliability!r}")
        ok = False
    if not ok:
        return None
    return Dataset(id=dataset_id, title=str(raw["title"]), publisher=str(raw.get("publisher", "")),
                   url=str(raw.get("url", "")), license=str(raw.get("license", "")),
                   reliability=reliability, snapshot=raw["snapshot"])


def _entity_type(name: str, where: str, ontology: Ontology, problems: list[str]) -> bool:
    entity = ontology.entities.get(name)
    if entity is None:
        problems.append(f"{where}: unknown object type {name!r}")
        return False
    if entity.abstract:
        problems.append(f"{where}: {name} is abstract; use one of its subtypes")
        return False
    return True


def _object(name: str, raw: object, ontology: Ontology, problems: list[str]) -> ObjectSpec | None:
    where = f"objects.{name}"
    if not NAME.match(name):
        problems.append(f"{where}: names are lower-case letters, digits and _")
        return None
    if not isinstance(raw, dict):
        problems.append(f"{where}: expected a mapping")
        return None
    kinds = [k for k in ("id", "identifier", "ref") if k in raw]
    if len(kinds) != 1:
        problems.append(f"{where}: needs exactly one of id (a record), identifier or ref (an existing object)")
        return None
    required = raw.get("required", True)
    if not isinstance(required, bool):
        problems.append(f"{where}.required: true or false")
        required = True

    if kinds == ["identifier"]:
        _unknown(raw, IDENTIFIER_KEYS, where, problems)
        kind = str(raw["identifier"])
        if kind not in IDENTIFIER_TYPES:
            problems.append(f"{where}.identifier: unknown kind {kind!r}; kinds are {', '.join(IDENTIFIER_TYPES)}")
            return None
        value = _value(raw.get("value"), f"{where}.value", problems) if "value" in raw else None
        if value is None:
            problems.append(f"{where}: needs a value")
        ifsc = _value(raw["ifsc"], f"{where}.ifsc", problems) if "ifsc" in raw else None
        if kind == "bank_account" and ifsc is None:
            problems.append(f"{where}: a bank account needs ifsc (account numbers are unique only within a bank)")
        return ObjectSpec(name, "identifier", required, identifier=kind, value=value, ifsc=ifsc)

    if kinds == ["ref"]:
        _unknown(raw, REF_KEYS, where, problems)
        template = str(raw["ref"])
        if not _columns_in(template):
            problems.append(f"{where}.ref: a template with at least one {{column}}")
        ref_type = raw.get("type")
        if ref_type is not None and not _entity_type(str(ref_type), f"{where}.type", ontology, problems):
            ref_type = None
        return ObjectSpec(name, "ref", required, ref=template, ref_type=None if ref_type is None else str(ref_type))

    _unknown(raw, RECORD_KEYS, where, problems)
    template = str(raw["id"])
    if not _columns_in(template):
        problems.append(f"{where}.id: a template with at least one {{column}}, e.g. \"bank-cust-{{customer_id}}\"")
    if "type" not in raw:
        problems.append(f"{where}: needs a type")
        return None
    raw_type = raw["type"]
    if isinstance(raw_type, str) and not TEMPLATE.search(raw_type):
        type_value = Value(literal=raw_type.strip())  # a bare word here is a type, not a column
    else:
        type_value = _value(raw_type, f"{where}.type", problems)
    if type_value and type_value.literal is not None and type_value.literal not in ontology.entities:
        problems.append(f"{where}.type: unknown object type {type_value.literal!r} (to read the type from a "
                        f"column, write {{column: {type_value.literal}, map: {{...}}}})")
        return None
    obj = ObjectSpec(name, "record", required, id=template, type=type_value,
                     type_from_pan=str(raw["type_from_pan"]) if raw.get("type_from_pan") else None)
    types = obj.possible_types()
    for type_name in sorted(types or ()):
        if not _entity_type(type_name, f"{where}.type", ontology, problems):
            types = None
    if obj.type_from_pan:
        types = None if types is None else types | set(india.PAN_ENTITY_TYPES.values())

    properties = raw.get("properties") or {}
    if not isinstance(properties, dict):
        problems.append(f"{where}.properties: expected a mapping of property to value")
        properties = {}
    for prop, spec in properties.items():
        prop = str(prop)
        if types is not None and not any(prop in ontology.properties(t) for t in types):
            problems.append(f"{where}.properties: no {' or '.join(sorted(types))} has a property {prop!r}")
            continue
        obj.properties[prop] = _values(spec, f"{where}.properties.{prop}", problems)

    identifiers = raw.get("identifiers") or {}
    if not isinstance(identifiers, dict):
        problems.append(f"{where}.identifiers: expected a mapping of kind to value")
        identifiers = {}
    for kind, spec in identifiers.items():
        kind = str(kind)
        if kind not in HELD_KINDS:
            problems.append(f"{where}.identifiers: unknown kind {kind!r}; kinds are {', '.join(sorted(HELD_KINDS))}")
            continue
        for i, item in enumerate(spec if isinstance(spec, list) else [spec]):
            item_where = f"{where}.identifiers.{kind}" + (f"[{i}]" if isinstance(spec, list) else "")
            ifsc = None
            if isinstance(item, dict) and "ifsc" in item:
                item = dict(item)
                ifsc = _value(item.pop("ifsc"), f"{item_where}.ifsc", problems)
            elif kind == "bank_account":
                problems.append(f"{item_where}: a bank account needs ifsc, e.g. {{column: account_no, ifsc: ifsc}}")
            value = _value(item, item_where, problems)
            if value:
                obj.identifiers.append((kind, value, ifsc))
    if "address" in raw:
        obj.address = _values(raw["address"], f"{where}.address", problems)
    return obj


def _link(i: int, raw: object, objects: dict[str, ObjectSpec], ontology: Ontology,
          problems: list[str]) -> LinkSpec | None:
    where = f"links[{i}]"
    if not isinstance(raw, dict):
        problems.append(f"{where}: expected a mapping")
        return None
    _unknown(raw, LINK_KEYS, where, problems)
    rel_name = str(raw.get("type", ""))
    rel = ontology.relationships.get(rel_name)
    if rel is None:
        problems.append(f"{where}.type: unknown relationship {rel_name!r}")
        return None
    where = f"links[{i}] ({rel_name})"
    ends = {}
    for end in ("from", "to"):
        names = raw.get(end)
        names = tuple(str(n) for n in (names if isinstance(names, list) else [names] if names else []))
        if not names:
            problems.append(f"{where}: needs {end}")
            return None
        for n in names:
            if n not in objects:
                problems.append(f"{where}.{end}: no object {n!r}")
                return None
        ends[end] = names
    for end, allowed in (("from", rel.source), ("to", rel.target)):
        for n in ends[end]:
            # Unknown type names were reported with their object.
            types = {t for t in objects[n].possible_types() or () if t in ontology.entities}
            if types and not any(ontology.is_a(t, a) for t in types for a in allowed):
                problems.append(f"{where}.{end}: {n} is a {' or '.join(sorted(types))}; "
                                f"{rel_name} {end} must be a {' or '.join(allowed)}")
    link = LinkSpec(rel_name, ends["from"], ends["to"], required=raw.get("required", False))
    if not isinstance(link.required, bool):
        problems.append(f"{where}.required: true or false")
        link.required = False
    if raw.get("key") is not None:
        link.key = str(raw["key"])
        if not _columns_in(link.key):
            problems.append(f"{where}.key: a template with at least one {{column}}")
    for end in ("valid_from", "valid_to"):
        if raw.get(end) is not None:
            setattr(link, end, _value(raw[end], f"{where}.{end}", problems))
    confidence = raw.get("confidence", 1.0)
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        if not 0 <= confidence <= 1:
            problems.append(f"{where}.confidence: between 0 and 1")
        link.confidence = float(confidence)
    else:
        link.confidence_value = _value(confidence, f"{where}.confidence", problems)
    properties = raw.get("properties") or {}
    if not isinstance(properties, dict):
        problems.append(f"{where}.properties: expected a mapping of property to value")
        properties = {}
    for prop, spec in properties.items():
        prop = str(prop)
        if prop not in rel.properties:
            problems.append(f"{where}.properties: {rel_name} has no property {prop!r}; "
                            f"it has {', '.join(rel.properties) or 'none'}")
            continue
        link.properties[prop] = _values(spec, f"{where}.properties.{prop}", problems)
    return link


# --- Rows ---------------------------------------------------------------------------

class _Reject(Exception):
    """A required object that a row cannot build."""

    def __init__(self, reason: str, detail: str = "", unresolved: bool = False):
        super().__init__(reason)
        self.reason = reason  # without values, for counting
        self.detail = detail or reason
        self.unresolved = unresolved


@dataclass
class RowResult:
    builder: GraphBuilder = field(default_factory=GraphBuilder)
    reject: _Reject | None = None
    invalid: list[tuple[str, str]] = field(default_factory=list)  # (what, detail)
    not_applicable: list[str] = field(default_factory=list)
    unresolved: int = 0
    links_skipped: int = 0


class _Rows:
    """Turns rows into nodes and links, one row at a time."""

    def __init__(self, store: Store, mapping: Mapping, file_name: str):
        self.store = store
        self.ontology = store.ontology
        self.mapping = mapping
        self.file_name = file_name
        self._exists: set[str] = set()

    def exists(self, node_id: str) -> bool:
        """Whether a current object, or one this run already wrote, has this id."""
        if node_id in self._exists:
            return True
        row = self.store.db.execute(
            "SELECT 1 FROM statements s JOIN datasets d ON d.id = s.dataset "
            f"WHERE s.subject_id = ? AND s.prop = ? AND ({CURRENT} OR s.dataset = ?) LIMIT 1",
            (node_id, SCHEMA_PROP, self.mapping.dataset.id)).fetchone()
        if row:
            self._exists.add(node_id)
        return row is not None

    def build(self, row: dict[str, str], line: int) -> RowResult:
        result = RowResult()
        env = {**row, "_row": str(line), "_file": self.file_name}
        for column in self.mapping.required:
            if not row.get(column):
                result.reject = _Reject(f"empty {column}")
                return result
        record_id = (render(self.mapping.record_id, env) if self.mapping.record_id else None) \
            or f"{self.file_name}:{line}"
        built: dict[str, str] = {}
        for spec in self.mapping.objects.values():
            try:
                build = {"record": self._record, "identifier": self._identifier_object, "ref": self._ref}[spec.kind]
                node_id = build(spec, env, record_id, result)
            except _Reject as exc:
                if exc.unresolved:
                    result.unresolved += 1
                if spec.required:
                    result.reject = exc
                    return result
                if exc.reason.startswith(f"{spec.name}: empty"):
                    continue
                if not exc.unresolved:
                    result.invalid.append((exc.reason, exc.detail))
                continue
            if node_id:
                built[spec.name] = node_id
        for link in self.mapping.links:
            missing = [end for end, names in (("from", link.sources), ("to", link.targets))
                       if not any(n in built for n in names)]
            if missing and link.required:
                ends = " or ".join(link.sources if missing[0] == "from" else link.targets)
                result.reject = _Reject(f"{link.type}: no {missing[0]} ({ends})")
                return result
            self._link(link, env, built, record_id, result)
        return result

    # Objects

    def _record(self, spec: ObjectSpec, env: dict, record_id: str, result: RowResult) -> str:
        node_id = render(spec.id, env, safe=True)
        if not node_id:
            empty = [c for c in _columns_in(spec.id) if not env.get(c)]
            raise _Reject(f"{spec.name}: empty {', '.join(empty)}")
        schema, type_problems = spec.type.first(env) if spec.type else (None, [])
        if schema is None and spec.type_from_pan and env.get(spec.type_from_pan):
            try:
                schema = india.parse_pan(env[spec.type_from_pan]).entity_type
            except ValueError:
                pass
        if schema is None:
            detail = "; ".join(type_problems) or "no type"
            raise _Reject(f"{spec.name}: no type", f"{spec.name}: {detail}")
        entity = self.ontology.entities.get(schema)
        if entity is None or entity.abstract:
            raise _Reject(f"{spec.name}: not an object type", f"{spec.name}: {schema!r} is not an object type")
        allowed = self.ontology.properties(schema)
        node = Node(node_id, schema)
        for prop, values in spec.properties.items():
            for value in values:
                found, problems = value.values(env)
                for problem in problems:
                    result.invalid.append((f"{spec.name}.{prop} ({value.label})", problem))
                if prop not in allowed:
                    if found:
                        result.not_applicable.append(f"{schema} has no {prop}")
                    continue
                for text in found:
                    try:
                        node.add(prop, allowed[prop].clean(text))
                    except SchemaError as exc:
                        result.invalid.append((f"{spec.name}.{prop} ({value.label})", str(exc)))
        result.builder.emit(node, record_id)
        for kind, value, ifsc in spec.identifiers:
            found, problems = value.values(env)
            for problem in problems:
                result.invalid.append((f"{spec.name}.{kind} ({value.label})", problem))
            ifsc_text = ifsc.first(env)[0] if ifsc else None
            for text in found:
                try:
                    self._identifier(result.builder, kind, node_id, text, ifsc_text, record_id)
                except ValueError as exc:
                    result.invalid.append((f"{spec.name}.{kind} ({value.label})", str(exc)))
        for value in spec.address:
            for text in value.values(env)[0]:
                address = result.builder.indian_address(text, record_id)
                result.builder.link("HAS_ADDRESS", node_id, address, record_id)
        return node_id

    def _identifier_object(self, spec: ObjectSpec, env: dict, record_id: str, result: RowResult) -> str:
        text, problems = spec.value.first(env)
        if text is None:
            if problems:
                raise _Reject(f"{spec.name}: invalid {spec.identifier}", f"{spec.name}: {'; '.join(problems)}")
            raise _Reject(f"{spec.name}: empty {spec.value.label}")
        ifsc = spec.ifsc.first(env)[0] if spec.ifsc else None
        try:
            return self._identifier(result.builder, spec.identifier, None, text, ifsc, record_id)
        except ValueError as exc:
            raise _Reject(f"{spec.name}: invalid {spec.identifier}", f"{spec.name}: {exc}") from None

    def _ref(self, spec: ObjectSpec, env: dict, record_id: str, result: RowResult) -> str:
        node_id = render(spec.ref, env, safe=True)
        if not node_id:
            empty = [c for c in _columns_in(spec.ref) if not env.get(c)]
            raise _Reject(f"{spec.name}: empty {', '.join(empty)}")
        if not self.exists(node_id):
            raise _Reject(f"{spec.name}: not in the database", f"{spec.name}: no object {node_id}", unresolved=True)
        return node_id

    @staticmethod
    def _identifier(builder: GraphBuilder, kind: str, owner: str | None, value: str, ifsc: str | None,
                    record_id: str) -> str:
        """Build an identifier node, linked to its holder if there is one. Raises ValueError."""
        if kind == "bank_account":
            if not ifsc:
                raise ValueError("no IFSC for the account")
            return builder.bank_account(owner, value, ifsc, record_id)
        if kind == "bank_branch":
            return builder.bank_branch(value, record_id)
        if kind in ("phone", "email"):
            if kind == "phone":
                if not re.search(r"\d{5}", re.sub(r"[\s()-]", "", value)):
                    raise ValueError(f"{value!r} is not a phone number")
                e164 = india.indian_mobile(value)
                value = "+" + e164 if e164 else value
            else:
                value = value.lower()
                if not EMAIL_RE.match(value):
                    raise ValueError(f"{value!r} is not an email address")
            schema = IDENTIFIER_TYPES[kind]
            node = Node(identifier_id(schema, value), schema)
            node.add("value", value)
            builder.emit(node, record_id)
            if owner:
                builder.link("HAS_IDENTIFIER", owner, node.id, record_id)
            return node.id
        return {
            "pan": builder.pan, "gstin": builder.gstin, "cin": builder.cin,
            "aadhaar": builder.aadhaar, "upi": builder.upi,
        }[kind](owner, value, record_id)

    # Links

    def _link(self, spec: LinkSpec, env: dict, built: dict[str, str], record_id: str, result: RowResult) -> None:
        source = next((built[n] for n in spec.sources if n in built), None)
        target = next((built[n] for n in spec.targets if n in built), None)
        if source is None or target is None:
            result.links_skipped += 1
            return
        where = f"{spec.type}"
        dates = {}
        for end in ("valid_from", "valid_to"):
            value = getattr(spec, end)
            if value is None:
                continue
            text, problems = value.first(env)
            for problem in problems:
                result.invalid.append((f"{where}.{end} ({value.label})", problem))
            if text:
                try:
                    dates[end] = Property(end, "date").clean(text)
                except SchemaError as exc:
                    result.invalid.append((f"{where}.{end} ({value.label})", str(exc)))
        confidence = spec.confidence
        if spec.confidence_value:
            text, problems = spec.confidence_value.first(env)
            try:
                if text is not None:
                    confidence = float(text)
                    if not 0 <= confidence <= 1:
                        raise ValueError
            except ValueError:
                result.invalid.append((f"{where}.confidence ({spec.confidence_value.label})",
                                       f"{text!r} is not a confidence between 0 and 1"))
                confidence = spec.confidence
        key = render(spec.key, env) if spec.key else ""
        link = Link(spec.type, source, target, confidence=confidence, key=key or "", **dates)
        allowed = self.ontology.relationship(spec.type).properties
        for prop, values in spec.properties.items():
            for value in values:
                found, problems = value.values(env)
                for problem in problems:
                    result.invalid.append((f"{where}.{prop} ({value.label})", problem))
                for text in found:
                    try:
                        link.add(prop, allowed[prop].clean(text))
                    except SchemaError as exc:
                        result.invalid.append((f"{where}.{prop} ({value.label})", str(exc)))
        if source != target:
            result.builder.links[link.edge_id()] = (link, record_id)


# --- Loading ------------------------------------------------------------------------

class _Abort(Exception):
    """Roll the run back: a check failed, or it is a dry run."""


def _fingerprint(item: Node | Link) -> tuple:
    props = tuple(sorted((p, tuple(v)) for p, v in item.props.items()))
    if isinstance(item, Node):
        return ("node", item.id, item.schema, props)
    return ("link", item.edge_id(), item.confidence, item.valid_from, item.valid_to, props)


def check_user(store: Store, user: str) -> None:
    """Loading a file changes what everyone sees, so it needs a supervisor or above."""
    defined = actions.Actions.load(store.ontology)
    role = actions.role_of(store, user)
    if defined.rank(role) < defined.rank(LOAD_ROLE):
        raise MappingError(f"loading a file needs the {LOAD_ROLE} role or above; {user} is {role or 'not a user'}")


def check_markings(store: Store, mapping: Mapping, user: str) -> None:
    """The mapping's markings must be defined and held by the loader, and keep the dataset's existing ones."""
    defined = actions.Actions.load(store.ontology).markings
    wanted = set(mapping.markings)
    unknown = sorted(wanted - set(defined))
    if unknown:
        raise MappingError(f"unknown marking(s) {', '.join(unknown)}; markings are {', '.join(defined)} "
                           "(defined in actions.yaml)")
    existing = security.dataset_markings(store).get(mapping.dataset.id, set())
    dropped = sorted(existing - wanted)
    if dropped:
        raise MappingError(f"dataset {mapping.dataset.id} is marked {', '.join(sorted(existing))}; the mapping must keep "
                           f"{', '.join(dropped)}. An admin who holds a marking can remove it with `markings unmark`.")
    missing = sorted(wanted - security.user_markings(store, user))
    if missing:
        raise MappingError(f"loading into a dataset marked {', '.join(sorted(wanted))} needs those markings; "
                           f"{user} does not hold {', '.join(missing)}")


def check_owner(store: Store, mapping: Mapping) -> None:
    """Refuse a dataset that another importer, or another mapping, writes.

    A snapshot load retires whatever the dataset's earlier runs said and this
    one does not, so loading a customer file into the transactions' dataset
    would retire every transaction.
    """
    dataset_id = mapping.dataset.id
    if dataset_id in RESERVED_DATASETS:
        raise MappingError(f"dataset {dataset_id} is reserved for the engine")
    if not store.db.execute("SELECT 1 FROM datasets WHERE id = ?", (dataset_id,)).fetchone():
        return
    reports = [json.loads(r["report"]) for r in store.db.execute(
        "SELECT report FROM ingest_runs WHERE dataset = ?", (dataset_id,))]
    if not reports or any("mapping" not in report for report in reports):
        raise MappingError(f"dataset {dataset_id} is written by another importer; give the mapping its own dataset id")
    others = sorted({r["mapping"]["name"] for r in reports if r.get("status") == "applied"} - {mapping.path.name})
    if others and mapping.dataset.snapshot:
        raise MappingError(f"dataset {dataset_id} is loaded with {', '.join(others)}; a snapshot load with "
                           f"{mapping.path.name} would retire its records. Give each mapping its own dataset id.")


def previous_accepted(store: Store, dataset_id: str) -> int | None:
    """Rows accepted by the dataset's last applied run, if any."""
    for row in store.db.execute("SELECT report FROM ingest_runs WHERE dataset = ? ORDER BY id DESC", (dataset_id,)):
        report = json.loads(row["report"])
        if report.get("status") == "applied":
            return report.get("rows", {}).get("accepted")
    return None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ingest(store: Store, mapping: Mapping, path: Path | str, user: str, dry_run: bool = False) -> dict:
    """Load one file through a mapping. Returns the run's report.

    The report's status is "applied", "failed" (a check failed or the file
    could not be read; nothing was written) or "dry-run" (everything was
    checked, nothing was written). Failed runs are logged in ingest_runs too.
    Raises MappingError if the user may not load files or the dataset belongs
    to another importer.
    """
    check_user(store, user)
    check_owner(store, mapping)
    check_markings(store, mapping, user)
    path = Path(path)
    started = now()
    data = path.read_bytes()
    report: dict = {
        "status": "applied",
        "run_by": user,
        "source": {"file": str(path.resolve()), "name": path.name, "sha256": _sha256(data), "bytes": len(data)},
        "mapping": {"file": str(mapping.path.resolve()) if mapping.path.name != "<mapping>" else "",
                    "name": mapping.path.name, "sha256": mapping.sha256, "version": mapping.version},
        "snapshot": mapping.dataset.snapshot,
        "markings": list(mapping.markings),
        "rows": {"read": 0, "accepted": 0, "rejected": 0},
        "counts": {}, "problems": {},
        "expectations": [], "failed": [],
    }

    def fail(reason: str) -> dict:
        report["status"], report["failed"] = "failed", [reason]
        if not dry_run:
            _log_failure(store, mapping, started, report, user)
        return report

    try:
        text = data.decode(mapping.encoding)
    except UnicodeDecodeError as exc:
        return fail(f"the file is not {mapping.encoding} text ({exc.reason} at byte {exc.start}); "
                    "set file.encoding in the mapping")
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=mapping.delimiter)
    header = [h.strip() for h in next(reader, [])]
    duplicates = sorted({h for h in header if h and header.count(h) > 1})
    if duplicates:
        return fail(f"columns named more than once: {', '.join(duplicates)}")
    missing = sorted(mapping.columns() - set(header))
    if missing:
        return fail(f"the file has no column {', '.join(repr(m) for m in missing)}; "
                    f"its columns are {', '.join(h for h in header if h)}"
                    + ("" if len(header) > 1 else f" (is the delimiter {mapping.delimiter!r} right?)"))

    rows = _Rows(store, mapping, path.name)
    checks = mapping.checks()
    unique = [str(c) for c in checks.get("unique") or ()]
    aadhaar_columns = mapping.aadhaar_columns()
    seen_keys: dict[tuple, int] = {}
    stats = {"duplicates": 0, "invalid": 0, "unresolved": 0, "links_skipped": 0}
    rejected, invalid, not_applicable = Counter(), Counter(), Counter()
    rejected_samples, invalid_samples, duplicate_samples = [], [], []
    written: set[tuple] = set()
    try:
        with store.ingest(mapping.dataset) as writer:
            # Marked before anything is written, in the same transaction.
            security.ensure_dataset_markings(store, mapping.dataset.id, mapping.markings, user)
            for line, cells in enumerate(reader, start=2):
                if not any(c.strip() for c in cells):
                    continue
                row = {name: (cells[i].strip() if i < len(cells) else "") for i, name in enumerate(header) if name}
                report["rows"]["read"] += 1
                key = tuple(row.get(c, "") for c in unique)
                if any(key):  # as in SQL, empty keys never collide
                    if key in seen_keys:
                        stats["duplicates"] += 1
                        if len(duplicate_samples) < SAMPLES:
                            duplicate_samples.append({"row": line, "same_as_row": seen_keys[key],
                                                      "key": {c: _masked(c, v, aadhaar_columns)
                                                              for c, v in zip(unique, key)}})
                    else:
                        seen_keys[key] = line
                result = rows.build(row, line)
                stats["unresolved"] += result.unresolved
                if result.reject:
                    report["rows"]["rejected"] += 1
                    rejected[result.reject.reason] += 1
                    if len(rejected_samples) < SAMPLES:
                        rejected_samples.append({"row": line, "reason": result.reject.detail})
                    continue
                report["rows"]["accepted"] += 1
                stats["links_skipped"] += result.links_skipped
                for what, detail in result.invalid:
                    stats["invalid"] += 1
                    invalid[what] += 1
                    if len(invalid_samples) < SAMPLES:
                        invalid_samples.append({"row": line, "value": what, "problem": detail})
                for message in result.not_applicable:
                    not_applicable[message] += 1
                # Nodes first: links need both ends stored.
                for node, record_id in result.builder.nodes.values():
                    if (fingerprint := _fingerprint(node)) not in written:
                        written.add(fingerprint)
                        writer.node(node, record_id)
                for link, record_id in result.builder.links.values():
                    if (fingerprint := _fingerprint(link)) not in written:
                        written.add(fingerprint)
                        writer.link(link, record_id)

            report["rejected"] = dict(rejected.most_common())
            report["rejected_samples"] = rejected_samples
            report["invalid_values"] = dict(invalid.most_common())
            report["invalid_samples"] = invalid_samples
            report["not_applicable"] = dict(not_applicable.most_common())
            report["duplicate_samples"] = duplicate_samples
            report["unresolved_refs"] = stats["unresolved"]
            report["links_skipped"] = stats["links_skipped"]
            report["expectations"] = _evaluate(checks, report["rows"], stats,
                                               previous_accepted(store, mapping.dataset.id)
                                               if mapping.dataset.snapshot else None)
            report["failed"] = [r["message"] for r in report["expectations"] if not r["passed"]]
            if report["failed"]:
                report["status"] = "failed"
            elif dry_run:
                report["status"] = "dry-run"
            report.update({"counts": dict(writer.counts), "problems": dict(writer.problems.most_common())})
            writer.extra.update({k: v for k, v in report.items() if k not in ("counts", "problems")})
            if report["status"] != "applied":
                raise _Abort
    except _Abort:
        if report["status"] == "failed" and not dry_run:
            _log_failure(store, mapping, started, report, user)
        return report
    row = store.db.execute("SELECT id FROM ingest_runs WHERE dataset = ? ORDER BY id DESC LIMIT 1",
                           (mapping.dataset.id,)).fetchone()
    report["run"] = row["id"]
    return report


def _evaluate(checks: dict, rows: dict, stats: dict, previous: int | None) -> list[dict]:
    results = []

    def result(name: str, limit: str, observed: str, passed: bool, message: str) -> None:
        results.append({"check": name, "limit": limit, "observed": observed, "passed": passed,
                        "message": message})

    read, accepted = rows["read"], rows["accepted"]
    if "min_rows" in checks:
        need = int(checks["min_rows"])
        result("min_rows", f">= {need}", str(accepted), accepted >= need,
               f"min_rows: {accepted} rows accepted, at least {need} needed")
    if "unique" in checks:
        columns = ", ".join(map(str, checks["unique"]))
        n = stats["duplicates"]
        result("unique", columns, f"{n} duplicate(s)", n == 0,
               f"unique: {n} row(s) repeat a {columns} seen earlier in the file")
    for name, observed, what in (("max_rejected_rows", rows["rejected"], "rows rejected"),
                                 ("max_invalid_values", stats["invalid"], "invalid values dropped"),
                                 ("max_unresolved_refs", stats["unresolved"], "references to unknown objects")):
        if name in checks:
            limit = Limit.parse(checks[name])
            result(name, f"<= {limit.text}", f"{observed} of {read} rows", limit.allows(observed, read),
                   f"{name}: {observed} {what} in {read} rows, limit {limit.text}")
    if "max_shrink" in checks and previous:
        limit = Limit.parse(checks["max_shrink"])
        shrink = max(0, previous - accepted)
        result("max_shrink", f"<= {limit.text}", f"{accepted} rows, last run {previous}",
               limit.allows(shrink, previous),
               f"max_shrink: {accepted} rows against {previous} in the last run; a snapshot this much smaller "
               f"would retire {shrink} records (limit {limit.text}). Check the file is complete.")
    return results


def _log_failure(store: Store, mapping: Mapping, started: str, report: dict, user: str) -> None:
    dataset = mapping.dataset
    with store.transaction():
        # The report holds samples of the file's values, so it is marked like the dataset.
        security.ensure_dataset_markings(store, dataset.id, mapping.markings, user)
        store.db.execute(
            "INSERT INTO datasets (id, title, publisher, url, license, reliability, snapshot) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING",
            (dataset.id, dataset.title, dataset.publisher, dataset.url, dataset.license,
             dataset.reliability, int(dataset.snapshot)))
        cursor = store.db.execute(
            "INSERT INTO ingest_runs (dataset, started, finished, report) VALUES (?, ?, ?, ?)",
            (dataset.id, started, now(), json.dumps(report)))
    report["run"] = cursor.lastrowid
