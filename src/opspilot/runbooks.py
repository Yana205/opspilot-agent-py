"""Runbook library with keyword retrieval (BM25).

No embeddings and no vector store: with a handful of runbooks, lexical scoring
with boosted title and tags is enough and it is fully deterministic.
`search_runbooks` is the seam where an embedding index would plug in.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources

_STOP_WORD_TEXT = (
    "a an and are as at be by for from has have in is it its of on or that the this to was were will with "
    "not no than then so do does did after before when which"
)
_STOP_WORDS = frozenset(_STOP_WORD_TEXT.split())


@dataclass(frozen=True)
class Runbook:
    id: str
    title: str
    tags: tuple[str, ...]
    body: str


@dataclass(frozen=True)
class RunbookHit:
    runbook: Runbook
    score: float
    matched: tuple[str, ...]


def _parse(filename: str, raw: str) -> Runbook:
    """Split a markdown file into its `---` front matter (id, title, tags) and body."""
    meta: dict[str, str] = {}
    body = raw
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", raw, flags=re.DOTALL)
    if match:
        body = match.group(2)
        for line in match.group(1).splitlines():
            key, _, value = line.partition(":")
            if value:
                meta[key.strip()] = value.strip()
    default_id = filename.removesuffix(".md")
    tags = tuple(tag.strip().lower() for tag in meta.get("tags", "").split(",") if tag.strip())
    return Runbook(id=meta.get("id", default_id), title=meta.get("title", default_id), tags=tags, body=body.strip())


@lru_cache
def load_runbooks() -> tuple[Runbook, ...]:
    folder = resources.files("opspilot") / "data" / "runbooks"
    files = sorted((item for item in folder.iterdir() if item.name.endswith(".md")), key=lambda item: item.name)
    return tuple(_parse(item.name, item.read_text(encoding="utf-8")) for item in files)


def tokenize(text: str) -> list[str]:
    words = re.sub(r"[^a-z0-9]+", " ", text.lower()).split()
    return [w for w in words if len(w) > 1 and w not in _STOP_WORDS]


def search_runbooks(query: str, k: int = 3, runbooks: tuple[Runbook, ...] | None = None) -> list[RunbookHit]:
    """Return the k best runbooks for a free text query, best first."""
    library = runbooks if runbooks is not None else load_runbooks()
    # Title and tags are repeated to weight them above body text.
    docs = [Counter(tokenize(" ".join([r.title] * 2 + [" ".join(r.tags)] * 3 + [r.body]))) for r in library]
    lengths = [sum(doc.values()) for doc in docs]
    average_length = sum(lengths) / max(len(docs), 1)
    k1, b = 1.4, 0.75  # the usual BM25 constants

    hits: list[RunbookHit] = []
    for runbook, doc, length in zip(library, docs, lengths, strict=True):
        score = 0.0
        matched: list[str] = []
        for term in dict.fromkeys(tokenize(query)):  # unique terms, original order
            frequency = doc.get(term, 0)
            if not frequency:
                continue
            docs_with_term = sum(1 for other in docs if term in other)
            idf = math.log(1 + (len(docs) - docs_with_term + 0.5) / (docs_with_term + 0.5))
            score += idf * (frequency * (k1 + 1)) / (frequency + k1 * (1 - b + b * length / average_length))
            matched.append(term)
        if score > 0:
            hits.append(RunbookHit(runbook=runbook, score=round(score, 2), matched=tuple(matched)))
    hits.sort(key=lambda hit: hit.score, reverse=True)
    return hits[:k]
