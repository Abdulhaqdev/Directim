"""Lid xabari uchun suhbatdan kerakli narsani topish: holati, mahsuloti va mijoz aytgan ism (AI'siz, oddiy qoidalar bilan)."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import NamedTuple

from .db import now, parse_iso
from .lang import to_latin

ANSWER_LIMIT = timedelta(minutes=2)
WAITING, CHATBOT, OPERATOR, FINISHED = "JAVOB KERAK", "Chatbot javob berdi", "Operator javob berdi", "Suhbat tugadi"


def _words(text: str | None) -> list[str]:
    """Taqqoslash uchun so'zlar: lotincha, kichik harf, tutuq belgisiz, x=h, takror harflarsiz («Рахмат!» → rahmat)."""
    plain = re.sub(r"['ʻʼ’‘`]", "", to_latin(text or "").lower().replace("x", "h"))
    return [re.sub(r"(.)\1+", r"\1", w) if w.isalpha() else w for w in re.findall(r"[^\W_]+", plain)]


# --- Holat ---
_BYE = set(_words("rahmat rahmatlar tashakkur xayr xayrlashamiz ko'rishguncha sog' salomat omon spasibo blagodaryu poka svidaniya"))
_BYE_EXTRA = set(_words("katta kattakon ko'p sizga sizlarga sizgayam ham aka opa uka singil ok okey hop xo'p mayli tushunarli yaxshi bo'ldi "
                        "bo'pti bo'ling bo'linglar bo'lsin alloh olloh rozi sizdan sizlardan uchun hammasi barchasi javob javobingiz "
                        "bolshoe ogromnoe do vam xayrli kun tun kech"))


def is_farewell(text: str | None) -> bool:
    """Mijoz faqat rahmat aytdi yoki xayrlashdi. Boshqa biror so'z yoki «?» bo'lsa — yo'q (savoli ko'rinmay qolmasin)."""
    words = _words(text)
    return "?" not in (text or "") and bool(_BYE.intersection(words)) and all(w in _BYE or w in _BYE_EXTRA for w in words)


class Talk(NamedTuple):
    status: str
    asked: dict | None      # mijozning oxirgi xabari
    answered: dict | None   # bizning oxirgi javobimiz
    overdue: bool           # oxirgi xabarga 2 daqiqa ichida javob ketmagan


def talk_state(messages: list[dict], open_question: bool = False, at: datetime | None = None) -> Talk:
    """messages — vaqt tartibida. open_question — mijozning savoli egasidan aniqlanmoqda, hali javobsiz."""
    last = next((i for i in range(len(messages) - 1, -1, -1) if messages[i]["role"] != "user"), -1)
    answered, pending = (messages[last] if last >= 0 else None), messages[last + 1:]
    asked = next((m for m in reversed(messages) if m["role"] == "user"), None)
    if asked and not open_question and all(is_farewell(m["text"]) for m in [asked, *pending]):
        return Talk(FINISHED, asked, answered, False)
    sent = parse_iso(pending[-1]["created_at"]) if pending else None
    overdue = bool(sent) and (at or now()) - sent >= ANSWER_LIMIT
    if overdue or not answered:
        return Talk(WAITING, asked, answered, overdue)
    return Talk(OPERATOR if answered["role"] == "operator" else CHATBOT, asked, answered, False)


# --- Mahsulot ---
_SKIP = set(_words("uchun va ila"))
_COMMON = set(_words("bolalar"))


def _same(a: str, b: str) -> bool:
    if a == b:
        return True
    if min(len(a), len(b)) < 4 or abs(len(a) - len(b)) > 3:
        return False
    return a.startswith(b) or b.startswith(a) or (min(len(a), len(b)) >= 6 and SequenceMatcher(None, a, b).ratio() >= 0.86)


def _name_words(name: str) -> list[list[str]]:
    """Mahsulotni taniydigan so'zlar to'plamlari: nomning izohsiz boshi yoki «bolalar» so'zisiz to'liq nom.
    Bitta so'z yetarli emas («O'smir» boshqa gapda ham uchraydi) — unda to'liq nom kerak."""
    head = [w for w in _words(re.split(r"\s[-–—]|\(", name)[0]) if w not in _SKIP]
    full = [w for w in _words(name) if w not in _SKIP]
    short = [w for w in full if w not in _COMMON]
    return [ws for ws in (head, short) if len(ws) > 1] or [full]


def find_product(text: str | None, products: list[dict]) -> dict | None:
    """Matnda nomi to'liq uchragan mahsulot (qo'shimcha va mayda imlo farqi bilan). Ikkitasi teng mos kelsa — hech biri."""
    words, best, tie = _words(text), None, False
    top = 0
    for p in products if words else []:
        score = max((len(name) for name in _name_words(p["name"]) if all(any(_same(n, w) for w in words) for n in name)), default=0)
        if not score:
            continue
        if score > top:
            best, top, tie = p, score, False
        elif score == top:
            tie = True
    return None if tie else best


# --- Ism ---
_NAME = re.compile(r"(?:\bismim|\bисмим|\bmenya zovut|\bменя зовут)\s*[:—–-]?\s*([^\W\d_][^\W\d_'ʻʼ’‘`-]+(?:['ʻʼ’‘`-][^\W\d_]+)*)", re.I)


def said_name(texts: list[str]) -> str | None:
    """Mijoz «ismim …» deb yozgan bo'lsa — o'sha ism (oxirgisi)."""
    return next((m.group(1) for t in reversed(texts) if (m := _NAME.search(t or ""))), None)
