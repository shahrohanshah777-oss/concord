"""docs/runbook.md, split into sections, and a search over them.

The search is lexical (BM25). With about a dozen sections, an embedding model would add a download
to every environment, CI included, and the eval measures whether the right section is found
(docs/decisions/0015). The cause sections' headings are the ids the agent names causes by.
"""

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    (
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "do",
        "does",
        "for",
        "from",
        "has",
        "have",
        "if",
        "in",
        "is",
        "it",
        "its",
        "no",
        "not",
        "of",
        "on",
        "or",
        "so",
        "that",
        "the",
        "then",
        "this",
        "to",
        "was",
        "what",
        "when",
        "which",
        "why",
        "with",
    )
)


@dataclass(frozen=True)
class Section:
    id: str
    title: str
    part: str  # "Symptoms" or "Causes"
    text: str


def _words(text: str) -> list[str]:
    return [word for word in _WORD.findall(text.lower()) if word not in _STOP]


def slug(title: str) -> str:
    return "-".join(_WORD.findall(title.lower()))


def parse(markdown: str) -> list[Section]:
    sections: list[Section] = []
    part, title = "", None
    lines: list[str] = []

    def close() -> None:
        if title is not None:
            sections.append(Section(slug(title), title, part, "\n".join(lines).strip()))

    for line in markdown.splitlines():
        if line.startswith("## "):
            close()
            part, title, lines = line[3:].strip(), None, []
        elif line.startswith("### "):
            close()
            title, lines = line[4:].strip(), []
        elif title is not None:
            lines.append(line)
    close()
    return sections


class Runbook:
    def __init__(self, sections: list[Section]) -> None:
        self.sections = sections
        self._docs = [Counter(_words(f"{s.title} {s.title} {s.text}")) for s in sections]
        self._average = sum(sum(d.values()) for d in self._docs) / max(len(self._docs), 1)
        containing: Counter[str] = Counter()
        for doc in self._docs:
            containing.update(doc.keys())
        total = len(self._docs)
        self._idf = {
            word: math.log(1 + (total - n + 0.5) / (n + 0.5)) for word, n in containing.items()
        }

    @classmethod
    def load(cls, path: Path) -> "Runbook":
        return cls(parse(path.read_text(encoding="utf-8")))

    @property
    def causes(self) -> list[str]:
        return [s.id for s in self.sections if s.part == "Causes"]

    def get(self, section_id: str) -> Section | None:
        return next((s for s in self.sections if s.id == section_id), None)

    def search(self, query: str, limit: int = 2) -> list[Section]:
        words = _words(query)
        k1, b = 1.2, 0.75
        scored = []
        for section, doc in zip(self.sections, self._docs, strict=True):
            length = sum(doc.values())
            score = 0.0
            for word in words:
                count = doc.get(word, 0)
                if count:
                    norm = count + k1 * (1 - b + b * length / self._average)
                    score += self._idf[word] * count * (k1 + 1) / norm
            scored.append((score, section))
        ranked = sorted(scored, key=lambda pair: -pair[0])
        return [section for score, section in ranked[:limit] if score > 0]
