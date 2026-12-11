"""Vietnamese tokenizer for BM25. Indexing and querying use the same function."""

import re
import unicodedata
from collections import Counter

from pyvi import ViTokenizer

# A run joined by - / . ; runs containing digits are codes (order, PO, lot, date, number)
_COMPOUND = re.compile(r"\w+(?:[-/.]\w+)*")
_DIGIT = re.compile(r"\d")
_ALNUM = re.compile(r"[^\W_]")


def _words(text: str) -> list[str]:
    if not text.strip():
        return []
    return [t for t in ViTokenizer.tokenize(text).split() if _ALNUM.search(t)]


def tokenize(text: str) -> list[str]:
    text = unicodedata.normalize("NFC", text).lower()
    tokens: list[str] = []
    position = 0
    for match in _COMPOUND.finditer(text):
        if not _DIGIT.search(match.group()):
            continue
        tokens.extend(_words(text[position : match.start()]))
        tokens.append(match.group())
        position = match.end()
    tokens.extend(_words(text[position:]))
    return tokens


def term_frequencies(text: str) -> Counter[str]:
    return Counter(tokenize(text))
