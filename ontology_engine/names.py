"""Name normalization and fuzzy matching, for screening and entity resolution."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

from . import countries

# Common transliterations of the same name, folded to one spelling. A starting
# list for Arabic-script names; extend it as matching misses show up.
VARIANTS = {
    "mohammed": "muhammad", "mohammad": "muhammad", "mohamed": "muhammad",
    "muhammed": "muhammad", "mohamad": "muhammad", "muhamad": "muhammad", "mohd": "muhammad",
    "ahmed": "ahmad", "ahmet": "ahmad",
    "abdel": "abd", "abdul": "abd", "abdal": "abd", "abdoul": "abd",
    "abdullah": "abdallah", "abdulla": "abdallah",
    "hussein": "husayn", "hussain": "husayn", "husain": "husayn", "hussien": "husayn",
    "husein": "husayn", "hussin": "husayn",
    "hassan": "hasan",
    "osama": "usama", "usamah": "usama",
    "yousef": "yusuf", "youssef": "yusuf", "yousuf": "yusuf", "yusef": "yusuf", "yousif": "yusuf",
    "omar": "umar", "omer": "umar",
    "osman": "uthman", "othman": "uthman", "usman": "uthman",
    "abou": "abu",
    "mahmoud": "mahmud", "mahmood": "mahmud",
    "mostafa": "mustafa", "moustafa": "mustafa", "mustapha": "mustafa",
    "khaled": "khalid",
    "saeed": "said",
    "yaseen": "yasin", "yassin": "yasin", "yassine": "yasin",
    "ebrahim": "ibrahim",
    "qaeda": "qaida",
    "hezbollah": "hizballah", "hizbullah": "hizballah", "hizbollah": "hizballah",
}
# Dropped when comparing names: articles and honorifics.
IGNORED = {"al", "el", "ul", "the", "dr", "mr", "mrs", "ms", "prof", "shri", "smt", "shrimati", "kumari"}
# Too common to narrow a search on their own.
COMMON = {
    "abu", "bin", "ibn", "bint", "abd", "muhammad", "ahmad", "ali", "the", "of", "and", "for",
    "de", "la", "le", "da", "do", "ltd", "llc", "co", "company", "inc", "limited", "corp",
    "corporation", "sa", "fze", "fzco", "fzc", "gmbh", "est", "establishment", "trading",
    "group", "general", "international", "foundation", "organization", "organisation",
}
# Religious and honorific titles. They are part of how people are named, so
# matching keeps them, but they say nothing about who someone is: "Haji
# Sahib" is roughly "Mr. Pilgrim". Only `distinctive` leaves them out.
TITLES = {
    "haji", "hajji", "hadji", "alhaji", "hafiz", "hafez", "mullah", "mulla", "maulvi", "mawlawi",
    "maulana", "mawlana", "qari", "sheikh", "shaykh", "sheik", "sahib", "saheb", "mufti",
}
PREFIX = 4  # search candidates share a token prefix this long, which tolerates typos at the end
MIN_CONTAINED_WORDS = 2  # distinctive words the shorter name needs for containment to count


def normalize(name: str) -> str:
    """Lower-case, strip accents and punctuation, and fold transliteration variants."""
    text = unicodedata.normalize("NFKD", name)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = re.sub(r"['`‘’ʼʻ´]", "", text)  # qa'ida -> qaida
    text = re.sub(r"\.(?=\w)", "", text)  # L.L.C. -> LLC
    text = re.sub(r"[\W_]+", " ", text)
    return " ".join(VARIANTS.get(token, token) for token in text.split())


def _drop_acronym(match: re.Match) -> str:
    inner = match.group(1).strip()
    if " " in inner or countries.lookup(inner):
        return f" {inner} "  # e.g. "(TANZANIA)" names a different branch: keep it
    return " "


def tokens(name: str) -> list[str]:
    # A bracketed single word is usually an acronym, as in "UMMAH TAMEER
    # E-NAU (UTN)", which other sources list as a separate alias.
    unbracketed = re.sub(r"\(([^()]*)\)", _drop_acronym, name)
    return [t for t in normalize(unbracketed if unbracketed.strip() else name).split() if t not in IGNORED]


def rare_tokens(name: str) -> list[str]:
    """Tokens that are not too common to identify anyone, such as 'abu' or 'company'."""
    return [t for t in tokens(name) if t not in COMMON]


def comparison_key(name: str) -> str:
    """Normalized tokens in sorted order, so word order does not matter."""
    return " ".join(sorted(tokens(name)))


def similarity(a: str, b: str) -> float:
    """0 to 1 similarity of two names, ignoring word order, case and accents."""
    ka, kb = comparison_key(a), comparison_key(b)
    if not ka or not kb:
        return 0.0
    if ka == kb:
        return 1.0
    # Same argument order as NameIndex.search, which keeps the query as seq2.
    return SequenceMatcher(None, kb, ka).ratio()


def distinctive(name: str) -> list[str]:
    """Rare tokens that are not titles: the words that identify someone."""
    return [t for t in rare_tokens(name) if t not in TITLES]


def _contained(a: set[str], b: set[str]) -> bool:
    short, long = sorted((a, b), key=len)
    return short < long and len(short - COMMON - TITLES) >= MIN_CONTAINED_WORDS


def contained(a: str, b: str) -> bool:
    """Whether every word of the shorter name appears in the longer one.

    Sources often add middle names or patronymics that others leave out:
    "Hamza bin Laden" is contained in "Hamza Usama Muhammad bin Laden", yet
    the two are only 0.67 similar as whole names. The shorter name needs two
    distinctive words, so neither "Abu Testa" nor "Haji Sahib" is contained
    in every longer name that includes it.
    """
    return _contained(set(tokens(a)), set(tokens(b)))


def _blocks(name: str) -> set[str]:
    return {t[:PREFIX] for t in rare_tokens(name) or tokens(name)}


@dataclass(frozen=True)
class Match:
    key: str
    score: float
    name: str


class NameIndex:
    """Names grouped by key (an entity id), searchable exactly or fuzzily."""

    def __init__(self) -> None:
        # key -> {name: comparison key}
        self._names: dict[str, dict[str, str]] = {}
        self._exact: dict[str, set[str]] = {}
        self._blocks: dict[str, set[str]] = {}

    def __len__(self) -> int:
        return len(self._names)

    def add(self, key: str, name: str) -> None:
        compared = comparison_key(name)
        if not compared:
            return
        self._names.setdefault(key, {})[name] = compared
        self._exact.setdefault(compared, set()).add(key)
        for block in _blocks(name):
            self._blocks.setdefault(block, set()).add(key)

    def names(self, key: str) -> set[str]:
        return set(self._names.get(key, ()))

    def exact(self, name: str) -> set[str]:
        """Keys with a name that matches after normalization."""
        return set(self._exact.get(comparison_key(name), ()))

    def search(self, name: str, limit: int = 10, threshold: float = 0.75,
               contained_score: float | None = None) -> list[Match]:
        """Best-scoring keys for a name, highest first.

        With `contained_score`, a name that contains the query or is contained
        in it (see `contained`) scores at least that much, even below
        `threshold`.
        """
        query = comparison_key(name)
        if not query:
            return []
        candidates: set[str] = set()
        for block in _blocks(name):
            candidates |= self._blocks.get(block, set())
        matcher = SequenceMatcher(autojunk=False)
        matcher.set_seq2(query)
        query_words = set(query.split())
        matches = []
        for key in candidates:
            best_score, best_name = 0.0, ""
            for candidate, compared in self._names[key].items():
                if compared == query:
                    score = 1.0
                else:
                    matcher.set_seq1(compared)
                    score = 0.0
                    # Cheap upper bounds first: most candidates fail them.
                    if matcher.real_quick_ratio() >= threshold and matcher.quick_ratio() >= threshold:
                        score = matcher.ratio()
                        if score < threshold:
                            score = 0.0
                    if (contained_score is not None and score < contained_score
                            and _contained(query_words, set(compared.split()))):
                        score = contained_score
                    if not score:
                        continue
                if score > best_score:
                    best_score, best_name = score, candidate
            if best_score:
                matches.append(Match(key, round(best_score, 3), best_name))
        matches.sort(key=lambda m: (-m.score, m.key))
        return matches[:limit]
