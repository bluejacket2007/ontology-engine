"""Propose SAME_AS matches between two datasets, for an analyst to review.

Candidates come from name matching, in three ways:

    names at least 0.85 similar                           start at that similarity
    people only: every word of one name is in the other   start at 0.85
    names at least 0.80 similar, and the records share a
      document, full birth date or cross-reference        start at that similarity

The second catches sources that add middle names or patronymics: "Hamza bin
Laden" against "Hamza Usama Muhammad bin Laden" is only 0.67 similar as a
whole. It needs two distinctive words in the shorter name, not counting
titles such as Haji or Mullah, and the records must share something besides
the name: a birth year, document, cross-reference or street address. Without
that, "Amir Khan" would match every longer name that includes it. It is for
people only: a group whose name
contains another's is usually a branch or affiliate ("Islamic State West
Africa Province"). The third keeps a spelling difference (Ragab and Rajab)
from hiding a shared passport or birth date. A shared 1 January birth date
does not count for it, since lists use that date when only the year is known.

Each candidate then moves up or down with the other evidence the two records
share or contradict. Every step is recorded, so an analyst can see why:

    same identity document number             +0.15
    another source links the two records      +0.15
    same full birth date                      +0.05
    same street address                       +0.05
    same birth year (no full date in common)  +0.02
    birth dates on both, no year in common    -0.30
    a nationality in common                   +0.03
    nationalities on both, none in common     -0.05

"Another source links them" means a cross-reference such as OpenSanctions'
referents: its record for an MHA listing names ofac-9758 as the same entity.
A shared document, full birth date or cross-reference is strong evidence; a shared birth year
or nationality is weak, since relatives share both. A shared street address
is strong for organizations and weak for people. Without strong
evidence, scores are capped, because some names prove little on their own:

    a person matched on name alone                    at most 0.85
    an organization matched through an alias          at most 0.85
    an inexact name match                             at most 0.80
    a name with one distinctive word ("Abu Anas")     at most 0.75

The alias cap is there because sources file related groups, predecessors and
branches under each other's names: OFAC lists "al-Jamaah al-Islamiyah" as an
alias of the Lebanese Muslim Brotherhood, which is not Jemaah Islamiyah.

Proposals need a final score of 0.75, with one exception. Lists often
disagree on birth dates (typos, estimates, transposed digits), and the birth
conflict alone pulls an exact name match down to 0.70. So a pair whose names
match exactly, with at least two distinctive words, is still proposed down
to 0.65, at the bottom of the queue. OFAC gives Iyad Ag Ghali's birth year as
1954 and the UN as 1958. Titles do not count as distinctive words here
either, so "Hafiz Saeed" born 1950 and "Hafiz Sa'id" born 1977 are not kept.

Last, a record that reaches the top band (0.95) with two records of the
other dataset is ambiguous: confirming both would merge those two as well.
All such proposals are capped at 0.9, below the top band, so they get a
person's review rather than a bulk confirmation. OFAC, for example, lists
the Revival of Islamic Heritage Society's Kuwait headquarters and its
Pakistan and Afghanistan offices separately; the UN lists only the offices,
under the same name. Pairs an analyst has rejected do not count.

Nothing merges until an analyst confirms a proposal. Confirming
writes a SAME_AS link to the `resolutions` dataset, signed with the
analyst's name, and graph queries then treat the two records as one.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from .model import Dataset, Link, document_kind, identifier_key
from .names import NameIndex, comparison_key, contained, distinctive, rare_tokens, similarity
from .schema import SchemaError
from .store import NAME_PROPS, Store, now

RESOLUTIONS = Dataset(
    id="resolutions",
    title="Analyst entity-resolution decisions",
    reliability="B",
    snapshot=False,
)
NAME_THRESHOLD = 0.85  # minimum name similarity to consider a pair at all
CONTAINED_NAME_SCORE = 0.85  # name score when every word of one name is in the other
LINKED_NAME_THRESHOLD = 0.80  # name bar for records sharing a document, birth date or cross-reference
MIN_SCORE = 0.75  # minimum final score to propose it
EXACT_NAME_MIN_SCORE = 0.65  # exact names are proposed down to this, despite a birth conflict
PER_ENTITY = 3  # most proposals kept for one record
TOP_BAND = 0.95  # proposals safe to confirm in bulk

AMBIGUOUS_CAP = 0.90
NAME_ONLY_CAP = 0.85
ALIAS_CAP = 0.85
INEXACT_NAME_CAP = 0.80
SHORT_NAME_CAP = 0.75

DOCUMENT_BONUS = 0.15
CROSS_REFERENCE_BONUS = 0.15
BIRTH_DATE_BONUS = 0.05
ADDRESS_BONUS = 0.05
BIRTH_YEAR_BONUS = 0.02
BIRTH_CONFLICT = -0.30
NATIONALITY_BONUS = 0.03
NATIONALITY_CONFLICT = -0.05


@dataclass
class Profile:
    """What one dataset says about an entity, reduced to what matching compares."""

    id: str
    schema: str
    names: set[str] = field(default_factory=set)
    primary: set[str] = field(default_factory=set)  # the subset that are primary names
    birth_dates: set[str] = field(default_factory=set)
    nationalities: set[str] = field(default_factory=set)
    documents: set[tuple[str, str]] = field(default_factory=set)  # (kind, normalized number)
    addresses: dict[str, str] = field(default_factory=dict)  # street address node id -> caption
    external_ids: set[str] = field(default_factory=set)  # this record's ids elsewhere, e.g. ofac-9758

    def all_ids(self) -> set[str]:
        return self.external_ids | {self.id}


@dataclass(frozen=True)
class Proposal:
    left: str
    right: str
    score: float
    evidence: tuple[str, ...]


def profiles(store: Store, dataset: str) -> dict[str, Profile]:
    """Profiles of every person and organization a dataset currently describes."""
    agents = set(store.ontology.descendants("Agent"))
    rows = list(store.entities())
    schemas = {row["id"]: row["schema"] for row in rows}
    captions = {row["id"]: row["caption"] for row in rows}
    found: dict[str, Profile] = {}
    for row in store.dataset_statements(dataset, ("$schema",)):
        if schemas.get(row["subject_id"]) in agents:
            found[row["subject_id"]] = Profile(row["subject_id"], schemas[row["subject_id"]])

    for row in store.dataset_statements(dataset, NAME_PROPS + ("birth_date", "external_id")):
        profile = found.get(row["subject_id"])
        if profile is None:
            continue
        if row["prop"] == "birth_date":
            profile.birth_dates.add(row["value"])
        elif row["prop"] == "external_id":
            profile.external_ids.add(row["value"])
        else:
            profile.names.add(row["value"])
            if row["prop"] == "name":
                profile.primary.add(row["value"])

    documents: dict[str, dict[str, set[str]]] = {}
    for row in store.dataset_statements(dataset, ("doc_type", "value")):
        documents.setdefault(row["subject_id"], {}).setdefault(row["prop"], set()).add(row["value"])
    for row in store.dataset_edges(dataset, ("NATIONAL_OF", "HAS_IDENTIFIER", "HAS_ADDRESS")):
        profile = found.get(row["source_id"])
        if profile is None:
            continue
        if row["schema"] == "NATIONAL_OF":
            profile.nationalities.add(row["target_id"])
        elif row["schema"] == "HAS_ADDRESS":
            # Only street addresses: sharing a city or country says little.
            if schemas.get(row["target_id"]) == "Address":
                profile.addresses[row["target_id"]] = captions[row["target_id"]]
        elif row["target_id"] in documents:
            doc = documents[row["target_id"]]
            for doc_type in doc.get("doc_type", ()):
                for number in doc.get("value", ()):
                    profile.documents.add(
                        (document_kind(doc_type), identifier_key("IdentityDocument", number))
                    )
    return found


def _is_primary(profile: Profile, name: str) -> bool:
    """Whether a name is one of the profile's primary names, in any word order."""
    return comparison_key(name) in {comparison_key(p) for p in profile.primary}


def score_pair(left: Profile, right: Profile, name_score: float, left_name: str,
               right_name: str) -> tuple[float, list[str]]:
    """Final score for a candidate pair, and the evidence behind it."""
    score = name_score
    evidence = [f"name {name_score:.2f}: {left_name!r} ~ {right_name!r}"]
    if name_score < 1 and contained(left_name, right_name):
        evidence[0] += " (every word of one is in the other)"
    people = "Person" in (left.schema, right.schema)
    # For people, aliases are mostly other spellings, so only groups are flagged.
    via_alias = not people and not (_is_primary(left, left_name) and _is_primary(right, right_name))
    strong = weak = False

    if shared := left.documents & right.documents:
        score += DOCUMENT_BONUS
        strong = True
        evidence.append("same document: " + ", ".join(f"{kind} {number}" for kind, number in sorted(shared)))

    if shared := (left.external_ids & right.all_ids()) | (right.external_ids & left.all_ids()):
        score += CROSS_REFERENCE_BONUS
        strong = True
        shown = sorted(shared, key=lambda ref: (not ref.startswith("opensanctions:"), ref))
        more = f" (+{len(shown) - 2} more)" if len(shown) > 2 else ""
        evidence.append("another source links them: " + ", ".join(shown[:2]) + more)

    if shared := left.addresses.keys() & right.addresses.keys():
        score += ADDRESS_BONUS
        if people:
            weak = True
        else:
            strong = True
        evidence.append("same address: " + "; ".join(sorted(left.addresses[a] for a in shared)))

    if left.birth_dates and right.birth_dates:
        full = {d for d in left.birth_dates & right.birth_dates if len(d) == 10}
        years = {d[:4] for d in left.birth_dates} & {d[:4] for d in right.birth_dates}
        if full:
            score += BIRTH_DATE_BONUS
            strong = True
            evidence.append(f"same birth date {min(full)}")
        elif years:
            score += BIRTH_YEAR_BONUS
            weak = True
            evidence.append(f"same birth year {min(years)}")
        else:
            score += BIRTH_CONFLICT
            evidence.append(
                f"birth years differ: {', '.join(sorted({d[:4] for d in left.birth_dates}))} vs "
                f"{', '.join(sorted({d[:4] for d in right.birth_dates}))}"
            )

    if left.nationalities and right.nationalities:
        if shared := left.nationalities & right.nationalities:
            score += NATIONALITY_BONUS
            weak = True
            evidence.append("shared nationality " + ", ".join(sorted(c.removeprefix("country-") for c in shared)))
        else:
            score += NATIONALITY_CONFLICT
            evidence.append("no nationality in common")

    caps = []
    if not strong:
        if not weak and people:
            caps.append((NAME_ONLY_CAP, "name only"))
        if via_alias:
            caps.append((ALIAS_CAP, "organization matched through an alias"))
        if name_score < 1:
            caps.append((INEXACT_NAME_CAP, "inexact name without a document or birth date"))
        if min(len(rare_tokens(left_name)), len(rare_tokens(right_name))) <= 1:
            caps.append((SHORT_NAME_CAP, "one distinctive word in the name"))
    for cap, reason in sorted(caps)[:1]:
        if score > cap:
            score = cap
            evidence.append(f"{reason}: capped at {cap}")
    return round(min(max(score, 0.0), 1.0), 3), evidence


def _compatible(store: Store, a: str, b: str) -> bool:
    try:
        store.ontology.merge_types(a, b)
        return True
    except SchemaError:
        return False


def _primary_first(profile: Profile) -> list[str]:
    # On equal scores the first name wins, so evidence shows primary names when it can.
    return sorted(profile.names, key=lambda name: (name not in profile.primary, name))


def flag_ambiguous(proposals: list[Proposal], rejected: set[tuple[str, str]] = frozenset()) -> list[Proposal]:
    """Cap top-band proposals that share a record with another top-band proposal."""
    top = [p for p in proposals if p.score >= TOP_BAND and (p.left, p.right) not in rejected]
    flagged = []
    for p in proposals:
        others = sorted(
            {q.right for q in top if q.left == p.left and q.right != p.right}
            | {q.left for q in top if q.right == p.right and q.left != p.left}
        )
        if p in top and others:
            note = f"also in the top band with {', '.join(others)}: capped at {AMBIGUOUS_CAP}"
            p = Proposal(p.left, p.right, AMBIGUOUS_CAP, p.evidence + (note,))
        flagged.append(p)
    return flagged


def _shared_keys(profile: Profile) -> set[tuple[str, ...]]:
    """Strong identifiers two records can share: documents, full birth dates, ids."""
    keys: set[tuple[str, ...]] = {("document", kind, number) for kind, number in profile.documents}
    # 1 January usually stands in for an unknown day, so it links too much.
    keys |= {("birth_date", d) for d in profile.birth_dates if len(d) == 10 and not d.endswith("-01-01")}
    keys |= {("id", ref) for ref in profile.all_ids()}
    return keys


def best_name(left: Profile, right: Profile) -> tuple[float, str, str]:
    """The best-matching pair of names. For people, containment counts as CONTAINED_NAME_SCORE."""
    people = left.schema == "Person"
    best = (0.0, "", "")
    for a in _primary_first(left):
        for b in _primary_first(right):
            score = similarity(a, b)
            if people and score < CONTAINED_NAME_SCORE and contained(a, b):
                score = CONTAINED_NAME_SCORE
            if score > best[0]:
                best = (score, a, b)
    return best


def _corroborated(left: Profile, right: Profile) -> bool:
    """Whether two records share anything besides a name."""
    return bool(left.documents & right.documents
                or left.external_ids & right.all_ids() or right.external_ids & left.all_ids()
                or left.addresses.keys() & right.addresses.keys()
                or {d[:4] for d in left.birth_dates} & {d[:4] for d in right.birth_dates})


def _containment_only(name_score: float, left_name: str, right_name: str) -> bool:
    """Whether a pair is a candidate only because one name contains the other."""
    return name_score < 1 and similarity(left_name, right_name) < NAME_THRESHOLD and contained(left_name, right_name)


def _kept_for_exact_name(score: float, min_score: float, name_score: float,
                         left_name: str, right_name: str) -> bool:
    """Whether an exact name match stays in the queue below the minimum score."""
    return (score < min_score <= MIN_SCORE and score >= EXACT_NAME_MIN_SCORE and name_score == 1.0
            and min(len(distinctive(left_name)), len(distinctive(right_name))) >= 2)


def match_profiles(lefts: dict[str, Profile], rights: dict[str, Profile],
                   compatible=lambda a, b: True, min_score: float = MIN_SCORE,
                   rejected: set[tuple[str, str]] = frozenset()) -> list[Proposal]:
    """Scored candidate pairs, each left profile against the right ones.

    `compatible(left_schema, right_schema)` says whether two types could merge.
    `rejected` pairs are still scored but do not make other pairs ambiguous.
    """
    index = NameIndex()
    by_key: dict[tuple[str, ...], set[str]] = {}
    for profile in rights.values():
        for name in _primary_first(profile):
            index.add(profile.id, name)
        for key in _shared_keys(profile):
            by_key.setdefault(key, set()).add(profile.id)

    proposals = []
    for left in lefts.values():
        best: dict[str, tuple[float, str, str]] = {}
        for name in _primary_first(left):
            for match in index.search(name, limit=10, threshold=NAME_THRESHOLD, contained_score=(
                    CONTAINED_NAME_SCORE if left.schema == "Person" else None)):
                if match.key not in best or match.score > best[match.key][0]:
                    best[match.key] = (match.score, name, match.name)
        # Records that share a strong identifier get a lower name bar.
        linked = set().union(*(by_key.get(key, ()) for key in _shared_keys(left))) - best.keys()
        for right_id in linked:
            found = best_name(left, rights[right_id])
            if found[0] >= LINKED_NAME_THRESHOLD:
                best[right_id] = found

        scored = []
        for right_id, (name_score, left_name, right_name) in best.items():
            right = rights[right_id]
            if right.id == left.id or not compatible(left.schema, right.schema):
                continue
            if _containment_only(name_score, left_name, right_name) and not _corroborated(left, right):
                continue
            score, evidence = score_pair(left, right, name_score, left_name, right_name)
            if _kept_for_exact_name(score, min_score, name_score, left_name, right_name):
                evidence.append(f"names match exactly, so kept for review below {MIN_SCORE}")
            elif score < min_score:
                continue
            scored.append(Proposal(left.id, right.id, score, tuple(evidence)))
        scored.sort(key=lambda p: (-p.score, p.right))
        proposals.extend(scored[:PER_ENTITY])
    return flag_ambiguous(proposals, rejected)


def find_matches(store: Store, left_dataset: str, right_dataset: str,
                 min_score: float = MIN_SCORE,
                 rejected: set[tuple[str, str]] = frozenset()) -> list[Proposal]:
    """Scored candidate pairs, each left record against the right dataset."""
    return match_profiles(profiles(store, left_dataset), profiles(store, right_dataset),
                          lambda a, b: _compatible(store, a, b), min_score, rejected)


def propose(store: Store, left_dataset: str, right_dataset: str,
            min_score: float = MIN_SCORE) -> dict[str, int]:
    """Refresh the review queue for two datasets.

    New pairs are added as pending; pending pairs that no longer qualify are
    dropped. Decided pairs keep their decision but get the latest score and
    evidence. Returns counts for a summary.
    """
    existing = {
        (r["left_id"], r["right_id"]): r["status"]
        for r in store.db.execute(
            "SELECT left_id, right_id, status FROM match_candidates "
            "WHERE left_dataset = ? AND right_dataset = ?", (left_dataset, right_dataset))
    }
    rejected = {pair for pair, status in existing.items() if status == "rejected"}
    proposals = find_matches(store, left_dataset, right_dataset, min_score, rejected)
    proposed_at = now()
    with store.db:
        for p in proposals:
            store.db.execute(
                "INSERT INTO match_candidates (left_id, right_id, left_dataset, right_dataset, score, "
                "evidence, proposed_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (left_id, right_id) DO UPDATE SET score = excluded.score, "
                "evidence = excluded.evidence, proposed_at = excluded.proposed_at",
                (p.left, p.right, left_dataset, right_dataset, p.score, json.dumps(p.evidence), proposed_at),
            )
        kept = {(p.left, p.right) for p in proposals}
        dropped = [pair for pair, status in existing.items() if status == "pending" and pair not in kept]
        store.db.executemany("DELETE FROM match_candidates WHERE left_id = ? AND right_id = ?", dropped)

    summary = {"proposals": len(proposals), "new": sum((p.left, p.right) not in existing for p in proposals),
               "dropped": len(dropped)}
    for p in proposals:
        band = "score >= 0.95" if p.score >= 0.95 else "0.85 to 0.95" if p.score >= 0.85 else "below 0.85"
        summary[band] = summary.get(band, 0) + 1
    summary["entities compared"] = len({p.left for p in proposals})
    return summary


def candidates(store: Store, status: str | None = "pending", min_score: float = 0.0,
               limit: int | None = None) -> list[dict]:
    """The review queue, highest score first: pairs whose records the store's viewer can both see."""
    sql = "SELECT * FROM match_candidates WHERE score >= ?"
    params: list = [min_score]
    if status:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY score DESC, left_id, right_id"
    if limit and store.visible is None:
        sql += " LIMIT ?"
        params.append(limit)
    rows = store.db.execute(sql, params)
    if store.visible is not None:
        seen: dict[str, bool] = {}

        def visible(entity_id: str) -> bool:
            if entity_id not in seen:
                seen[entity_id] = store.sees(entity_id)
            return seen[entity_id]

        rows = [r for r in rows if visible(r["left_id"]) and visible(r["right_id"])][:limit or None]
    return [{**dict(row), "evidence": json.loads(row["evidence"])} for row in rows]


def decide(store: Store, pairs: list[tuple[str, str]], confirm: bool, decided_by: str) -> int:
    """Confirm or reject proposals. Returns how many were decided.

    Confirming writes a SAME_AS link. Rejecting a pair that was confirmed
    removes that link again; the queue row keeps who decided and when.
    """
    status = "confirmed" if confirm else "rejected"
    decided_at = now()
    done = 0
    with store.ingest(RESOLUTIONS) as writer:
        for left, right in pairs:
            row = store.db.execute(
                "SELECT score, status FROM match_candidates WHERE left_id = ? AND right_id = ?", (left, right)
            ).fetchone()
            if row is None:
                raise KeyError(f"no proposal for {left} and {right}")
            if confirm:
                link = Link("SAME_AS", left, right, props={
                    "judgement": ["confirmed"], "score": [str(row["score"])], "decided_by": [decided_by],
                })
                writer.link(link, record_id=f"{left}={right}")
            elif row["status"] == "confirmed":
                store.retract(store.edge_key("SAME_AS", left, right)[0], RESOLUTIONS.id)
            store.db.execute(
                "UPDATE match_candidates SET status = ?, decided_by = ?, decided_at = ? "
                "WHERE left_id = ? AND right_id = ?", (status, decided_by, decided_at, left, right),
            )
            done += 1
    return done
