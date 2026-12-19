"""Panelda ko'rsatish uchun yordamchilar: vaqt yozuvlari, avatar rangi, yozishmani Instagram'dagidek guruhlash."""
from __future__ import annotations

import re
from datetime import timedelta, timezone

from .db import now, parse_iso
from .media import is_meta_url

TASHKENT = timezone(timedelta(hours=5))
MONTHS = ("yanvar", "fevral", "mart", "aprel", "may", "iyun", "iyul", "avgust", "sentabr", "oktabr", "noyabr", "dekabr")
TIME_GAP = timedelta(hours=1)  # shundan uzoq tanaffusdan keyin suhbatda vaqt yoziladi

# Agent mijoz xabari oldiga qo'yadigan izohlar (logic._describe_message) — matndan ajratib, kichik yozuv qilib ko'rsatiladi
_NOTE = re.compile(r"\[(Mijoz [^\]]+|Kommentda yozdi|media|bo'sh xabar)\]\s*")

CATEGORIES = {"SAVOL": ("Savol", "ok"), "XARID": ("Xarid", "ok"), "SHIKOYAT": ("Shikoyat", "warn"), "SALBIY": ("Salbiy", "danger"),
              "HAQORAT": ("Haqorat", "danger"), "SPAM": ("Spam", "danger"), "NEYTRAL": ("Iliq fikr", ""), "BOSHQA": ("Boshqa", ""),
              "?": ("Javob kutmoqda", "warn"), "-": ("O'tkazib yuborildi", "")}


def local_time(value: str | None, fmt: str = "%d.%m %H:%M") -> str:
    """UTC ISO vaqtni Toshkent vaqtiga o'giradi."""
    dt = parse_iso(value)
    return dt.astimezone(TASHKENT).strftime(fmt) if dt else ""


def ago(value: str | None) -> str:
    """Instagram'dagidek qisqa vaqt: «5 daq», «3 soat», «2 kun»."""
    dt = parse_iso(value)
    if not dt:
        return ""
    minutes = int((now() - dt).total_seconds() // 60)
    if minutes < 1:
        return "hozir"
    for limit, size, unit in ((60, 1, "daq"), (24 * 60, 60, "soat"), (7 * 24 * 60, 24 * 60, "kun"), (8 * 7 * 24 * 60, 7 * 24 * 60, "hafta")):
        if minutes < limit:
            return f"{minutes // size} {unit}"
    return local_time(value, "%d.%m.%Y")


def day_time(value: str | None) -> str:
    """Suhbat ichidagi vaqt ajratgichi: «Bugun 14:05», «12-dekabr, 14:05»."""
    dt = parse_iso(value)
    if not dt:
        return ""
    local, today = dt.astimezone(TASHKENT), now().astimezone(TASHKENT).date()
    days = (today - local.date()).days
    if days in (0, 1):
        return f"{'Kecha' if days else 'Bugun'} {local:%H:%M}"
    year = f" {local.year}" if local.year != today.year else ""
    return f"{local.day}-{MONTHS[local.month - 1]}{year}, {local:%H:%M}"


def until(value: str | None) -> str:
    """Pauza tugash vaqti, qisqa: «14:22», «ertaga 02:05», undan uzoq bo'lsa sanasi bilan."""
    dt = parse_iso(value)
    if not dt:
        return ""
    days = (dt.astimezone(TASHKENT).date() - now().astimezone(TASHKENT).date()).days
    return {0: "", 1: "ertaga "}.get(days, local_time(value, "%d.%m ")) + local_time(value, "%H:%M")


def color(text) -> int:
    """Avatar rangi (0-3): bitta odam hamma sahifada bir xil rangda turadi."""
    return sum(map(ord, str(text or ""))) % 4


def category(code: str | None) -> tuple[str, str]:
    """(o'zbekcha nomi, belgi rangi)"""
    return CATEGORIES.get(code or "", (code or "", ""))


def message_parts(text: str | None) -> tuple[list[str], str]:
    """Xabar boshidagi [izohlar] va matnning o'zi."""
    notes, rest = [], text or ""
    while m := _NOTE.match(rest):
        note = m.group(1).removeprefix("Mijoz ").replace("ig_post", "post").replace("ephemeral", "bir marta ko'riladigan rasm")
        notes.append(note[:1].upper() + note[1:])
        rest = rest[m.end():]
    return notes, rest.strip()


def preview(text: str | None) -> str:
    """Ro'yxatdagi bir qatorlik matn."""
    notes, body = message_parts(text)
    return body or ", ".join(dict.fromkeys(notes))


def post_card(m: dict) -> dict:
    """Ulashilgan post/reels kartasi. Begona postning Instagram havolasi berilmaydi — o'rniga faylning o'zi ochiladi."""
    reels = m["kind"] == "reels"
    link = m["link"] or (m["url"] if not m["file"] and is_meta_url(m["url"]) else None)
    return {"label": "Reels" if reels else "Post", "title": m["title"], "image": m["id"] if m["file"] else None, "link": link,
            "action": "Instagram'da ochish" if m["link"] else ("Videoni ochish" if reels else "Postni ochish")}


def thread(messages: list[dict], media: dict[int, list[dict]] | None = None) -> list[dict]:
    """Xabarlar ketma-ketligi: vaqt ajratgichlari va bir tomonning ketma-ket xabarlaridan iborat guruhlar."""
    out: list[dict] = []
    prev = None
    for m in messages:
        at = parse_iso(m["created_at"])
        if prev is None or (at and at - prev > TIME_GAP):
            out.append({"kind": "time", "text": day_time(m["created_at"])})
        prev = at or prev
        notes, body = message_parts(m["text"])
        if out[-1]["kind"] != m["role"]:
            out.append({"kind": m["role"], "items": []})
        saved = (media or {}).get(m.get("id"), [])
        images = [x["id"] for x in saved if x["kind"] == "image" and x["file"]]
        posts = [post_card(x) for x in saved if x["kind"] != "image"]
        # rasm yoki postning o'zi ko'rinib turibdi — «... yubordi» yozuvi ortiqcha
        hide = (["Rasm yubordi"] if images else []) + (["Post yubordi", "Reels yubordi"] if posts else []) + (["Media"] if saved else [])
        notes = [n for n in notes if n not in hide]
        out[-1]["items"].append({"notes": notes, "body": body, "images": images, "posts": posts, "source": m["source"], "at": m["created_at"]})
        out[-1]["at"] = m["created_at"]
    return out
