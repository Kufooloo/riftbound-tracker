"""Text normalization and alias matching used to find candidate entity mentions."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from typing import Iterable

_APOSTROPHES = "'’‘`´"
_NON_WORD = re.compile(r"[^a-z0-9#]+")

# Aliases this short or this common cause too many false hits on their own.
MIN_ALIAS_LEN = 3
STOP_ALIASES = {
    "the", "and", "for", "you", "all", "one", "two", "go", "run", "fight", "rune", "gear",
    "spell", "unit", "legend", "battlefield", "token",
}


def normalize(text: str) -> str:
    """Lower-case, strip accents and apostrophes, collapse everything else to single spaces."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    for ch in _APOSTROPHES:
        text = text.replace(ch, "")
    return _NON_WORD.sub(" ", text).strip()


def aliases_for_name(name: str) -> set[str]:
    """Aliases derived from a catalog name, e.g. 'Jinx, Loose Cannon' -> {'jinx loose cannon', 'jinx'}."""
    out = {normalize(name)}
    if "," in name:
        head = normalize(name.split(",", 1)[0])
        if head:
            out.add(head)
    if " - " in name:
        out.add(normalize(name.split(" - ", 1)[0]))
    return {a for a in out if len(a) >= MIN_ALIAS_LEN and a not in STOP_ALIASES}


class AliasIndex:
    """Finds aliases inside normalized text on word boundaries, longest match first."""

    def __init__(self, pairs: Iterable[tuple[str, int]]) -> None:
        self.by_alias: dict[str, set[int]] = defaultdict(set)
        for alias, entity_id in pairs:
            alias = normalize(alias)
            if len(alias) >= MIN_ALIAS_LEN and alias not in STOP_ALIASES:
                self.by_alias[alias].add(entity_id)
        self.max_words = max((len(a.split()) for a in self.by_alias), default=0)

    def find(self, text: str) -> dict[str, set[int]]:
        """Return {alias: entity_ids} for every alias found. Overlapping shorter matches are skipped."""
        words = normalize(text).split()
        found: dict[str, set[int]] = {}
        i = 0
        while i < len(words):
            matched = 0
            for n in range(min(self.max_words, len(words) - i), 0, -1):
                candidate = " ".join(words[i:i + n])
                if candidate in self.by_alias:
                    found[candidate] = self.by_alias[candidate]
                    matched = n
                    break
            i += matched or 1
        return found


def mentions_riftbound(text: str) -> bool:
    """True if the text names the game, including hashtags and forms like 'riftboundtcg'."""
    return "riftbound" in normalize(text)


def is_relevant(text: str, index: AliasIndex) -> bool:
    """Keep a post if it names Riftbound, or names two or more distinct catalog aliases."""
    if mentions_riftbound(text):
        return True
    return len(index.find(text)) >= 2
