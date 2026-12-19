"""Suhbatdagi rasmlar: turini aniqlash, diskka saqlash, eski rasmlarni Instagram'dan topish.

Instagram bergan havola vaqt o'tib ishlamay qoladi, shuning uchun rasm kelishi bilan data/media/ ga saqlanadi."""
from __future__ import annotations

import logging
import re
import secrets
from pathlib import Path
from urllib.parse import urlparse

from .db import parse_iso

log = logging.getLogger("media")

MAX_BYTES = 15_000_000
KINDS = {"image": "image", "ig_post": "post", "share": "post", "ig_reel": "reels", "reel": "reels"}
TYPES = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}
PHOTO_NOTE = "[Mijoz rasm yubordi]"
MATCH_SECONDS = 180                            # bazadagi va Instagram'dagi vaqt farqi (webhook kechikib kelishi mumkin)
_META_HOSTS = ("fbsbx.com", "fbcdn.net", "cdninstagram.com")


def image_ext(data: bytes) -> str | None:
    """Fayl turini ichidagi baytlardan aniqlaydi (serverning Content-Type'iga ishonmaymiz)."""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def is_meta_url(url: str) -> bool:
    """Faqat Instagram/Facebook fayl serverlari: webhook orqali serverni boshqa manzilga so'rov yuborishga majburlab bo'lmasin."""
    u = urlparse(url or "")
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host == h or host.endswith("." + h) for h in _META_HOSTS)


def is_instagram_link(url: str | None) -> bool:
    u = urlparse(url or "")
    return u.scheme == "https" and (u.hostname or "").lower() in ("www.instagram.com", "instagram.com")


def attachments_of(message: dict) -> list[dict]:
    """Webhook xabaridagi rasm, post va reelslar: [{"url", "kind", "post_id", "title"}]."""
    out, seen = [], set()
    for a in message.get("attachments") or []:
        kind, p = KINDS.get(a.get("type")), a.get("payload") or {}
        if not kind or not p.get("url"):
            continue
        if kind == "image":
            out.append({"url": p["url"], "kind": kind})
            continue
        post_id = str(p.get("ig_post_media_id") or p.get("reel_video_id") or p.get("id") or "")
        if (post_id or p["url"]) in seen:  # bitta post «share» va «ig_post» bo'lib ikki marta kelishi mumkin
            continue
        seen.add(post_id or p["url"])
        out.append({"url": p["url"], "kind": kind, "post_id": post_id or None, "title": str(p.get("title") or "").strip()[:2000] or None})
    return out


def same_caption(a: str | None, b: str | None) -> bool:
    """Post matni bir xilmi (Instagram ulashilgan post matnini qisqartirib berishi mumkin)."""
    a, b = (" ".join(str(t or "").split()).rstrip(".… ") for t in (a, b))
    return a == b != "" or (min(len(a), len(b)) >= 20 and (a.startswith(b) or b.startswith(a)))


def save(folder: Path, data: bytes, ext: str) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{secrets.token_hex(16)}.{ext}"
    (folder / name).write_bytes(data)
    return name


async def restore_old_images(db, account: dict, ig) -> int:
    """Rasm saqlanmay qolgan eski xabarlar uchun rasmni Instagram'dagi suhbatdan topadi (mijoz va vaqt bo'yicha).
    Faqat navbatga qo'yadi, yuklab olishni Agent.retry_media bajaradi. Topilganlar sonini qaytaradi."""
    waiting: dict[str, list[dict]] = {}
    for m in db.messages_without_media(account["id"], PHOTO_NOTE):
        waiting.setdefault(str(m["igsid"]), []).append(m)
    found = 0
    if not waiting:
        return 0
    for c in await ig.conversations(limit=1000, pages=20):
        ids = {str(p.get("id")) for p in (c.get("participants") or {}).get("data") or []}
        igsid = next((i for i in waiting if i in ids), None)
        if not igsid:
            continue
        try:
            photos = [p for p in await ig.conversation_images(c["id"]) if str(p["from"]) == igsid and parse_iso(p["at"])]
        except Exception as e:  # noqa: BLE001 — bitta suhbat ochilmasa, qolganlari davom etadi
            log.warning("Eski rasmlar: suhbat o'qilmadi: %s", e)
            continue
        pairs = sorted((abs((parse_iso(p["at"]) - parse_iso(m["created_at"])).total_seconds()), i, j)
                       for i, m in enumerate(waiting[igsid]) for j, p in enumerate(photos))
        used_m, used_p = set(), set()
        for gap, i, j in pairs:  # eng yaqin juftliklar birinchi, har rasm bitta xabarga
            if gap > MATCH_SECONDS or i in used_m or j in used_p:
                continue
            used_m.add(i)
            used_p.add(j)
            for url in photos[j]["urls"]:
                db.add_media(waiting[igsid][i]["id"], url)
            found += 1
    return found
