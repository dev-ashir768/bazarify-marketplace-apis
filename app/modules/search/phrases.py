"""Search-box phrase suggestions mined from product titles (no hand-kept lists).

Typing "prayer mat" offers "prayer mat", "prayer mat stand", "prayer mat for kids" ...
because those phrases really exist in the catalog, most common first. Pure functions so
they are unit-tested without a cluster.
"""

import re
from collections import Counter

_WORD = re.compile(r"[^\W_]+", re.UNICODE)
MAX_WORDS = 4
_FILLER = frozenset("a an and the for of in on at to with by from or is are my your".split())


def _dangling(phrase_words: list[str]) -> bool:
    """A phrase must not end on a filler word or a bare number ("bottle with", "balloons 37")."""
    last = phrase_words[-1]
    return last in _FILLER or last.isdigit()


def words(text: str) -> list[str]:
    return [w.lower() for w in _WORD.findall(text)]


def suggest_phrases(prefix: str, titles: list[str], limit: int = 8) -> list[str]:
    """Phrases that continue `prefix` (last word may be partial), ranked by how many titles use them."""
    typed = words(prefix)
    if not typed:
        return []
    head, last = typed[:-1], typed[-1]
    size = len(typed)
    counts: Counter[str] = Counter()
    for title in titles:
        toks = words(title)
        for i in range(len(toks) - size + 1):
            if toks[i : i + size - 1] != head or not toks[i + size - 1].startswith(last):
                continue
            end = i + size
            # the completed phrase itself, then up to two more words after it
            for stop in range(end, min(end + 2, len(toks), i + MAX_WORDS) + 1):
                if not _dangling(toks[i:stop]):
                    counts[" ".join(toks[i:stop])] += 1
            break  # one match per title keeps one long title from dominating
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], len(kv[0].split()), kv[0]))
    return [phrase for phrase, _ in ranked[:limit]]
