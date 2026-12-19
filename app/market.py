"""Shoxmarket (CPA market): lidni mahsulotning o'z oqimiga yuborish.

Mahsulot raqami (offer_id) sayt manzilidan olinadi, oqim kaliti (stream) mahsulotda saqlanadi.
Bitta raqam bitta mahsulot uchun DUPLICATE_DAYS kun ichida faqat bir marta yuboriladi."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Callable

import httpx

from .db import DB

log = logging.getLogger("market")

SITE = "https://shoxmarket.uz"
SOURCE = "sayt:shoxmarket.uz"
DUPLICATE_DAYS = 7
_PRODUCT_URL = re.compile(r"^https?://(?:www\.)?shoxmarket\.uz/product/(\d+)/?$", re.I)


def offer_id(product: dict | None) -> str | None:
    """Mahsulotning Shoxmarket'dagi raqami: shoxmarket.uz/product/15 → 15."""
    m = _PRODUCT_URL.match((product or {}).get("source_url") or "")
    return m.group(1) if m else None


def problem(product: dict | None) -> str | None:
    """Nega bu mahsulotni Shoxmarket'ga yuborib bo'lmaydi (bo'lsa — None)."""
    if not product:
        return "mahsulot tanlanmagan"
    name = f"«{product['name']}»"
    if not offer_id(product):
        return f"{name} Shoxmarket'ga bog'lanmagan"
    if not product.get("in_stock", 1):
        return f"{name} tugagan deb belgilangan"
    if not (product.get("stream") or "").strip():
        return f"{name} uchun oqim kiritilmagan"
    return None


@dataclass
class Sent:
    status: str          # yuborildi | xato | noaniq | takror | yopiq
    message: str         # odam o'qiydigan natija
    market_id: str = ""


class Market:
    def __init__(self, db: DB, api_key: Callable[[], str], endpoint: str, http: httpx.AsyncClient | None = None):
        self.db = db
        self.api_key = api_key
        self.endpoint = endpoint
        self.http = http or httpx.AsyncClient(timeout=12)

    @property
    def enabled(self) -> bool:
        return bool(self.api_key())

    def sendable(self, products: list[dict]) -> list[dict]:
        return [p for p in products if problem(p) is None]

    async def _on_site(self, product: dict) -> bool:
        """Mahsulot sahifasi hali bormi. Sayt javob bermasa — bor deb hisoblaymiz (qarorni Shoxmarket qiladi)."""
        try:
            r = await self.http.get(product["source_url"], follow_redirects=True, timeout=5,
                                    headers={"User-Agent": "Mozilla/5.0 (compatible; SotuvAgentCatalog/1.0)"})
        except httpx.HTTPError:
            return True
        return r.status_code not in (404, 410)

    async def send(self, lead: dict, product: dict | None, name: str, phone: str, who: str, force: bool = False) -> Sent:
        if not self.enabled:
            return Sent("yopiq", "Shoxmarket API kaliti kiritilmagan (panel → Ulanishlar)")
        if reason := problem(product):
            return Sent("yopiq", reason)
        offer = offer_id(product)
        # Band qilish va tekshirish bitta qadamda: ikki kishi birdan bossa ham bitta buyurtma ketadi
        order_id, earlier = self.db.reserve_market_order(lead, product, phone, offer, who, DUPLICATE_DAYS, force)
        if not order_id:
            if earlier["status"] == "noaniq":
                return Sent("takror", "Oldingi yuborishga javob kelmagan. Shoxmarket panelida tekshiring, yo'q bo'lsa «Qayta yuborish»ni bosing")
            return Sent("takror", f"Bu raqam «{product['name']}» uchun allaqachon yuborilgan"
                                  + (f" (#{earlier['market_id']})" if earlier.get("market_id") else ""))
        if not await self._on_site(product):
            self.db.set_out_of_site(product["id"])
            result = Sent("xato", "mahsulot Shoxmarket saytidan olib tashlangan, «tugagan» deb belgilandi")
        else:
            result = await self._create(product, offer, name, phone, order_id)
        self.db.finish_market_order(order_id, result.status, result.market_id, result.message)
        return result

    async def _create(self, product: dict, offer: str, name: str, phone: str, order_id: int) -> Sent:
        body = {"api_key": self.api_key(), "stream": product["stream"].strip(), "offer_id": offer, "name": name,
                "phone": phone, "lead_id": f"direct-{order_id}"}
        try:
            r = await self.http.post(self.endpoint, data=body)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return Sent("xato", "Shoxmarket bilan aloqa yo'q, lid yuborilmadi")
        except httpx.HTTPError as e:  # so'rov ketgan, javob kelmagan — lid yetgan bo'lishi ham mumkin
            log.warning("Shoxmarket javob bermadi: %s", type(e).__name__)
            return Sent("noaniq", "javob kelmadi")
        try:
            data = r.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return Sent("xato", f"HTTP {r.status_code}") if 400 <= r.status_code < 500 else Sent("noaniq", f"tushunarsiz javob (HTTP {r.status_code})")
        message = str(data.get("message") or data.get("msg") or "")[:200]
        if data.get("ok") is True or data.get("success") is True:
            return Sent("yuborildi", message, str(data.get("id") or ""))
        if r.status_code >= 500:
            return Sent("noaniq", message or f"HTTP {r.status_code}")
        return Sent("xato", message or f"HTTP {r.status_code}")
