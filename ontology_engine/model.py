"""Records that ingestors build and the store turns into statements."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field


def make_id(prefix: str, *parts: object) -> str:
    """Deterministic id, so re-ingesting a source updates rather than duplicates."""
    key = "|".join(str(part).strip() for part in parts)
    return f"{prefix}-{hashlib.sha1(key.encode('utf-8')).hexdigest()[:16]}"


def identifier_key(schema: str, value: str) -> str:
    """Normalize an identifier so the same one from any source gets the same id."""
    value = value.strip()
    if schema == "Phone":
        return re.sub(r"\D", "", value).lstrip("0")
    if schema == "Website":
        value = re.sub(r"^[a-z]+://", "", value.lower())
        return value.removeprefix("www.").rstrip("/")
    if schema == "CryptoWallet":
        # Hex addresses (Ethereum and its tokens) are case-insensitive; base58
        # addresses (Bitcoin, Tron) are not.
        return value.lower() if value.lower().startswith("0x") else value
    if schema == "IdentityDocument":
        return re.sub(r"[^0-9A-Za-z]", "", value).upper()
    return value.lower()


def identifier_id(schema: str, value: str) -> str:
    """Id for an identifier node: Email, Phone, Website or CryptoWallet."""
    return make_id(schema.lower(), identifier_key(schema, value))


def document_kind(doc_type: str) -> str:
    """Coarse kind of an identity document, since sources name the same kind differently."""
    lowered = doc_type.lower()
    if "passport" in lowered:
        return "passport"
    if re.search(r"national id|national identi|identification (number|card)|identity card|personal id", lowered):
        return "national-id"
    return lowered


def document_id(doc_type: str, number: str, country: str | None) -> str:
    """Id for an IdentityDocument. Numbers are only unique within a kind and issuing country."""
    return make_id("identitydocument", document_kind(doc_type), country or "",
                   identifier_key("IdentityDocument", number))


@dataclass(frozen=True)
class Dataset:
    id: str
    title: str
    publisher: str = ""
    url: str = ""
    license: str = ""
    # Admiralty source grade: A (completely reliable) to F (cannot be judged).
    reliability: str = "F"
    # True if each ingest run restates the whole dataset, as a sanctions list
    # export does: statements a run leaves out stop being current. False for
    # sources that only ever add, such as analyst case notes.
    snapshot: bool = True


def _add(props: dict[str, list[str]], prop: str, value: object) -> None:
    if value is None:
        return
    text = str(value).strip()
    if not text:
        return
    values = props.setdefault(prop, [])
    if text not in values:
        values.append(text)


@dataclass
class Node:
    id: str
    schema: str
    props: dict[str, list[str]] = field(default_factory=dict)

    def add(self, prop: str, value: object) -> None:
        _add(self.props, prop, value)

    def first(self, prop: str) -> str | None:
        values = self.props.get(prop)
        return values[0] if values else None


@dataclass
class Link:
    schema: str
    source: str
    target: str
    props: dict[str, list[str]] = field(default_factory=dict)
    confidence: float = 1.0
    # When the relationship held in the world, as ISO dates.
    valid_from: str | None = None
    valid_to: str | None = None
    # Tells apart repeated links between the same pair, e.g. two transfers.
    key: str = ""

    def add(self, prop: str, value: object) -> None:
        _add(self.props, prop, value)

    def edge_id(self) -> str:
        return make_id("edge", self.schema, self.source, self.target, self.key)
