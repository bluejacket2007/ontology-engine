"""Load the ontology and check entities and relationships against it."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import india

DEFAULT_PATH = Path(__file__).with_name("ontology.yaml")

DATE_RE = re.compile(r"^\d{4}(-(0[1-9]|1[0-2])(-(0[1-9]|[12]\d|3[01]))?)?$")
COUNTRY_RE = re.compile(r"^[a-z]{2}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
NUMBER_RE = re.compile(r"^-?\d+(\.\d+)?$")
FREE_TEXT_TYPES = {"name", "string", "text", "identifier", "url", "phone"}
TRUE_WORDS = {"true", "yes", "1"}
FALSE_WORDS = {"false", "no", "0"}
CHECKED_TYPES = {"date", "country", "number", "bool", "email", "enum"}
# Value types: canonical form of a value, or ValueError with the reason.
VALUE_TYPES = {
    "pan": lambda text: india.parse_pan(text).value,
    "gstin": lambda text: india.parse_gstin(text).value,
    "cin": lambda text: india.parse_cin(text).value,
    "ifsc": lambda text: india.parse_ifsc(text).value,
    "upi": lambda text: india.parse_upi(text).value,
}
PROPERTY_TYPES = FREE_TEXT_TYPES | CHECKED_TYPES | set(VALUE_TYPES)


class SchemaError(ValueError):
    """An entity, relationship or value that the ontology does not allow."""


@dataclass(frozen=True)
class Property:
    name: str
    type: str
    multi: bool = False
    required: bool = False
    values: tuple[str, ...] = ()
    description: str = ""

    def clean(self, value: object) -> str:
        """Return `value` in canonical form, or raise SchemaError."""
        text = str(value).strip()
        if not text:
            raise SchemaError(f"{self.name}: empty value")
        kind = self.type
        if kind == "date":
            if not DATE_RE.match(text):
                raise SchemaError(f"{self.name}: {text!r} is not an ISO date")
        elif kind == "country":
            text = text.lower()
            if not COUNTRY_RE.match(text):
                raise SchemaError(f"{self.name}: {text!r} is not an ISO country code")
        elif kind == "number":
            text = text.replace(",", "")
            if not NUMBER_RE.match(text):
                raise SchemaError(f"{self.name}: {text!r} is not a number")
        elif kind == "bool":
            lowered = text.lower()
            if lowered in TRUE_WORDS:
                text = "true"
            elif lowered in FALSE_WORDS:
                text = "false"
            else:
                raise SchemaError(f"{self.name}: {text!r} is not true or false")
        elif kind == "email":
            text = text.lower()
            if not EMAIL_RE.match(text):
                raise SchemaError(f"{self.name}: {text!r} is not an email address")
        elif kind == "enum":
            text = text.lower()
            if text not in self.values:
                raise SchemaError(f"{self.name}: {text!r} is not one of {', '.join(self.values)}")
        elif kind in VALUE_TYPES:
            try:
                text = VALUE_TYPES[kind](text)
            except ValueError as exc:
                raise SchemaError(f"{self.name}: {exc}") from None
        elif kind not in FREE_TEXT_TYPES:
            raise SchemaError(f"{self.name}: unknown property type {kind!r}")
        return text


@dataclass(frozen=True)
class EntityType:
    name: str
    parent: str | None
    abstract: bool
    description: str
    pass_through: bool | None
    caption: tuple[str, ...]
    properties: dict[str, Property] = field(default_factory=dict)


@dataclass(frozen=True)
class RelationshipType:
    name: str
    source: tuple[str, ...]
    target: tuple[str, ...]
    symmetric: bool
    description: str
    properties: dict[str, Property] = field(default_factory=dict)


def _properties(spec: dict | None) -> dict[str, Property]:
    props = {}
    for name, attrs in (spec or {}).items():
        attrs = dict(attrs)
        attrs["values"] = tuple(attrs.get("values", ()))
        try:
            props[name] = Property(name=name, **attrs)
        except TypeError as exc:
            raise SchemaError(f"property {name}: {exc}") from None
    return props


class Ontology:
    """Entity types with single inheritance, and typed relationships between them."""

    def __init__(self, data: dict):
        self.version = str(data.get("version", ""))
        self.value_types: dict[str, str] = {
            name: (spec or {}).get("description", "") for name, spec in (data.get("value_types") or {}).items()
        }
        self.entities: dict[str, EntityType] = {}
        for name, spec in data["entities"].items():
            spec = spec or {}
            self.entities[name] = EntityType(
                name=name,
                parent=spec.get("parent"),
                abstract=bool(spec.get("abstract", False)),
                description=spec.get("description", ""),
                pass_through=spec.get("pass_through"),
                caption=tuple(spec.get("caption", ())),
                properties=_properties(spec.get("properties")),
            )
        edge_properties = _properties(data.get("edge_properties"))
        self.relationships: dict[str, RelationshipType] = {}
        for name, spec in data["relationships"].items():
            self.relationships[name] = RelationshipType(
                name=name,
                source=tuple(spec["source"]),
                target=tuple(spec["target"]),
                symmetric=bool(spec.get("symmetric", False)),
                description=spec.get("description", ""),
                properties={**edge_properties, **_properties(spec.get("properties"))},
            )
        self._check()

    @classmethod
    def load(cls, path: Path | str = DEFAULT_PATH) -> Ontology:
        with open(path, encoding="utf-8") as fh:
            return cls(yaml.safe_load(fh))

    def _check(self) -> None:
        for name in self.value_types:
            if name not in VALUE_TYPES:
                raise SchemaError(f"value type {name}: no implementation in schema.VALUE_TYPES")
        owners = [(e.name, e.properties) for e in self.entities.values()]
        owners += [(r.name, r.properties) for r in self.relationships.values()]
        for owner, props in owners:
            for prop in props.values():
                if prop.type not in PROPERTY_TYPES:
                    raise SchemaError(f"{owner}.{prop.name}: unknown property type {prop.type!r}")
        for entity in self.entities.values():
            if entity.parent is not None and entity.parent not in self.entities:
                raise SchemaError(f"{entity.name}: unknown parent {entity.parent}")
            seen = set()
            for name in self.ancestors(entity.name):
                if name in seen:
                    raise SchemaError(f"{entity.name}: inheritance cycle")
                seen.add(name)
        for rel in self.relationships.values():
            for name in rel.source + rel.target:
                if name not in self.entities:
                    raise SchemaError(f"{rel.name}: unknown entity type {name}")

    # --- Type hierarchy -----------------------------------------------------

    def entity_type(self, name: str) -> EntityType:
        try:
            return self.entities[name]
        except KeyError:
            raise SchemaError(f"unknown entity type {name!r}") from None

    def relationship(self, name: str) -> RelationshipType:
        try:
            return self.relationships[name]
        except KeyError:
            raise SchemaError(f"unknown relationship {name!r}") from None

    def ancestors(self, name: str) -> list[str]:
        """`name` followed by its parents, up to the root."""
        chain = []
        current: str | None = name
        while current is not None and current not in chain:
            chain.append(current)
            current = self.entities[current].parent
        return chain

    def is_a(self, name: str, parent: str) -> bool:
        return parent in self.ancestors(name)

    def descendants(self, name: str) -> list[str]:
        return [other for other in self.entities if self.is_a(other, name)]

    def properties(self, name: str) -> dict[str, Property]:
        """All properties of a type, including inherited ones."""
        props: dict[str, Property] = {}
        for ancestor in reversed(self.ancestors(name)):
            props.update(self.entities[ancestor].properties)
        return props

    def caption_props(self, name: str) -> tuple[str, ...]:
        for ancestor in self.ancestors(name):
            if self.entities[ancestor].caption:
                return self.entities[ancestor].caption
        return ("name",)

    def pass_through(self, name: str) -> bool:
        """Whether graph searches may travel through nodes of this type."""
        for ancestor in self.ancestors(name):
            setting = self.entities[ancestor].pass_through
            if setting is not None:
                return setting
        return True

    def merge_types(self, a: str, b: str) -> str:
        """The more specific of two types on the same branch."""
        if self.is_a(a, b):
            return a
        if self.is_a(b, a):
            return b
        raise SchemaError(f"types {a} and {b} are not compatible")

    def relationships_for(self, name: str) -> list[tuple[str, RelationshipType]]:
        """Relationships a type can take part in, as ("source" | "target", rel)."""
        found = []
        for rel in self.relationships.values():
            if any(self.is_a(name, allowed) for allowed in rel.source):
                found.append(("source", rel))
            if any(self.is_a(name, allowed) for allowed in rel.target):
                found.append(("target", rel))
        return found

    # --- Validation ---------------------------------------------------------

    def _clean(
        self, owner: str, allowed: dict[str, Property], props: dict[str, list[str]]
    ) -> tuple[dict[str, list[str]], list[str]]:
        cleaned: dict[str, list[str]] = {}
        problems = []
        for prop, values in props.items():
            spec = allowed.get(prop)
            if spec is None:
                problems.append(f"{owner}: unknown property {prop!r}")
                continue
            for value in values:
                try:
                    value = spec.clean(value)
                except SchemaError as exc:
                    problems.append(f"{owner}.{exc}")
                    continue
                bucket = cleaned.setdefault(prop, [])
                if value in bucket:
                    continue
                if bucket and not spec.multi:
                    problems.append(f"{owner}.{prop}: extra value {value!r} dropped")
                    continue
                bucket.append(value)
        return cleaned, problems

    def check_entity(
        self, schema: str, props: dict[str, list[str]]
    ) -> tuple[dict[str, list[str]], list[str]]:
        """Clean an entity's properties.

        Returns the cleaned properties and a list of problems with values that
        were dropped. Raises SchemaError if the entity cannot be stored at all.
        """
        entity = self.entity_type(schema)
        if entity.abstract:
            raise SchemaError(f"{schema} is abstract")
        allowed = self.properties(schema)
        cleaned, problems = self._clean(schema, allowed, props)
        missing = [name for name, spec in allowed.items() if spec.required and name not in cleaned]
        if missing:
            raise SchemaError(f"{schema}: missing required {', '.join(missing)}")
        return cleaned, problems

    def check_edge(
        self, schema: str, source_schema: str, target_schema: str, props: dict[str, list[str]]
    ) -> tuple[dict[str, list[str]], list[str]]:
        """Check a relationship's endpoints and clean its properties."""
        rel = self.relationship(schema)
        if not any(self.is_a(source_schema, allowed) for allowed in rel.source):
            raise SchemaError(f"{schema}: source cannot be a {source_schema}")
        if not any(self.is_a(target_schema, allowed) for allowed in rel.target):
            raise SchemaError(f"{schema}: target cannot be a {target_schema}")
        return self._clean(schema, rel.properties, props)
