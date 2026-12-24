"""O'zbekcha yozuv: model ba'zan bitta so'zda kirill va lotin harflarini aralashtiradi («қолдиring»)."""
from __future__ import annotations

import re

_WORD = re.compile(r"[^\W\d_]+(?:['ʻʼ’‘`][^\W\d_]+)*")
_APOS = "'ʻʼ’‘`"
_TO_CYR = {"sh": "ш", "ch": "ч", "yo": "ё", "yu": "ю", "ya": "я", "ye": "е", "o'": "ў", "g'": "ғ",
           **dict(zip("abdefghijklmnopqrstuvxyzc", "абдефгҳижклмнопқрстувхйзс"))}
_TO_LAT = {"ш": "sh", "ч": "ch", "ё": "yo", "ю": "yu", "я": "ya", "ў": "o'", "ғ": "g'", "ъ": "'", "ь": "", "э": "e", "ц": "ts", "ы": "i",
           "щ": "sh", **dict(zip("абвгдежзийклмнопрстуфхқҳ", "abvgdejziyklmnoprstufxqh"))}

_cyr = lambda c: "Ѐ" <= c <= "ӿ"  # noqa: E731
_lat = lambda c: c.isalpha() and c.isascii()  # noqa: E731


def is_cyrillic(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    return bool(letters) and sum(_cyr(c) for c in letters) > len(letters) / 2


def _convert(word: str, table: dict[str, str]) -> str:
    out, i = [], 0
    while i < len(word):
        for size in (2, 1):
            part = word[i:i + size]
            key = "".join("'" if c in _APOS else c for c in part.lower())
            if len(part) == size and key in table:
                new = table[key]
                out.append(new[:1].upper() + new[1:] if part[0].isupper() else new)
                break
        else:
            out.append(word[i])
        i += size
    return "".join(out)


def to_latin(text: str) -> str:
    return _WORD.sub(lambda m: _convert(m.group(), _TO_LAT), text)


def fix_mixed(text: str | None) -> str | None:
    """Ichida ikki alifbo aralashgan so'zlarni matnning asosiy alifbosiga o'tkazadi.
    «BabyNestни» kabi lotincha nomga kirillcha qo'shimcha ulangan so'zlar o'zgarmaydi."""
    if not text:
        return text
    cyrillic = is_cyrillic(text)

    def fix(m: re.Match) -> str:
        word = m.group()
        if not (any(map(_cyr, word)) and any(map(_lat, word))):
            return word
        if not cyrillic:
            return _convert(word, _TO_LAT)
        lead = next((i for i, c in enumerate(word) if _cyr(c)), 0)
        if lead > 1 and any(c.isupper() for c in word[:lead]) and all(_cyr(c) for c in word[lead:]):
            return word  # nom + qo'shimcha
        return _convert(word, _TO_CYR)
    return _WORD.sub(fix, text)
