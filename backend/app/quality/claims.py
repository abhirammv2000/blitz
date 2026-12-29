"""Finds the figures a text claims, and whether the research contains them.

A figure is supported when the research has the same value of the same kind: "40%" is not supported by a page that
says "40 integrations", and "$1.2B" is supported by "$1.2 billion".

What this cannot see: a figure spelled out in words ("half of all teams"), and a real figure used for the wrong thing,
such as a competitor's number credited to the company. Those still need a reader.
"""

from __future__ import annotations

import re
from typing import NamedTuple

_FIGURE = re.compile(
    r"(?<![\w.,])(?P<currency>[$€£]\s?)?"
    r"(?P<number>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:(?P<letter>[kmbt]|mm|bn)\b|[\s-]?(?P<word>thousand|million|billion|trillion)\b)?"
    r"(?:\s?(?P<percent>%|percent\b|per cent\b)|(?P<times>x\b)|\s(?P<times_word>times\b))?",
    re.IGNORECASE,
)
_SCALE = {
    "k": 1e3, "thousand": 1e3,
    "m": 1e6, "mm": 1e6, "million": 1e6,
    "b": 1e9, "bn": 1e9, "billion": 1e9,
    "t": 1e12, "trillion": 1e12,
}  # fmt: skip
_RANGE = re.compile(r"\s?(?:-|\u2013|\u2014|to)\s?")
_NOT_A_COUNT = re.compile(r"(?:19|20)\d\d|\d+m|[48][kK]")
_URL = re.compile(r"https?://\S+")
# the number of a standard is a name, not a claim
_STANDARD = re.compile(r"\b(?:ISO|IEC|RFC|SOC|PCI|NIST|SP)(?:/IEC)?[\s-]*$", re.IGNORECASE)

# Scores the research step works out itself. They say nothing about the company that a customer should read.
_NOT_A_SOURCE = ("aeo_score", "aeo_details")


class Figure(NamedTuple):
    text: str
    kind: str  # "percent", "money", "times" or "count"
    value: float
    at_least: bool = False  # written as "50k+"


def _kind(match: re.Match) -> str:
    if match["percent"]:
        return "percent"
    if match["times"] or match["times_word"]:
        return "times"
    return "money" if match["currency"] else "count"


def _scale(match: re.Match) -> str:
    return (match["letter"] or match["word"] or "").lower()


def figures(text: str) -> list[Figure]:
    """Every number in a text, small ones included."""
    text = _URL.sub(" ", text)
    matches = [m for m in _FIGURE.finditer(text) if not _STANDARD.search(text[max(0, m.start() - 12) : m.start()])]
    kinds, scales = [_kind(m) for m in matches], [_scale(m) for m in matches]
    for i in range(len(matches) - 1):
        # both ends of a range share what is only written once: "40-50%", "$535-537.5 million"
        if not _RANGE.fullmatch(text[matches[i].end() : matches[i + 1].start()]):
            continue
        if not scales[i] and kinds[i] in ("count", "money"):
            scales[i] = scales[i + 1]
        if kinds[i] == "count":
            kinds[i] = kinds[i + 1]
        elif kinds[i] == "money" and kinds[i + 1] == "count":
            kinds[i + 1] = "money"
    return [
        Figure(
            m.group().strip(),
            kind,
            round(float(m["number"].replace(",", "")) * _SCALE.get(scale, 1), 6),
            text[m.end() : m.end() + 1] == "+",
        )
        for m, kind, scale in zip(matches, kinds, scales, strict=True)
    ]


def claims(text: str) -> list[Figure]:
    """The figures a reader would take as a fact: percentages, money, multiples, and counts of 1,000 or more.

    Left out: small counts ("3 tips"), years, "5 times a week", "15m" for minutes, 4K and 8K video, and 0% and 100%,
    which are mostly figures of speech.
    """
    found = []
    for f in figures(text):
        if f.kind == "count" and (f.value < 1000 or _NOT_A_COUNT.fullmatch(f.text)):
            continue
        if (f.kind == "percent" and f.value in (0, 100)) or f.text.lower().endswith("times"):
            continue
        found.append(f)
    return found


def _texts(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [t for v in value.values() for t in _texts(v)]
    if isinstance(value, list):
        return [t for v in value for t in _texts(v)]
    return [] if value is None or isinstance(value, bool) else [str(value)]


def _source_texts(research: dict) -> list[str]:
    return [t for field, value in research.items() if field not in _NOT_A_SOURCE for t in _texts(value)]


class Evidence:
    """The figures one company's research contains."""

    def __init__(self, research: dict):
        self._texts = _source_texts(research)
        self._known = {(f.kind, f.value) for text in self._texts for f in figures(text)}

    def supports(self, claim: Figure) -> bool:
        if (claim.kind, claim.value) in self._known:
            return True
        # "$1B+" is a fair way to write $1.25 billion
        if claim.at_least and claim.kind in ("count", "money"):
            if any(kind == claim.kind and claim.value <= value < 1.5 * claim.value for kind, value in self._known):
                return True
        # a page may give an amount without the sign ("USD 50 million")
        return claim.kind == "money" and claim.value >= 1000 and ("count", claim.value) in self._known

    def unsupported(self, text: str) -> list[Figure]:
        return [c for c in claims(text) if not self.supports(c)]

    def facts(self, limit: int = 25) -> list[str]:
        """Sentences from the research that carry a figure, for a writer who needs a real one."""
        found: dict[str, None] = {}
        for text in self._texts:
            for sentence in re.split(r"(?<=[.!?])\s+|\n+", _URL.sub("", text)):
                sentence = " ".join(sentence.split())
                if 20 <= len(sentence) <= 300 and claims(sentence):
                    found.setdefault(sentence)
        return list(found)[:limit]
