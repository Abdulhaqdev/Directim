"""CPA saytlar (Shoxmarket, ZiyoMarket, Went): mahsulotni saytga bog'lash, narxini yangilab turish va lidni oqimga yuborish.

Uchala sayt bitta dvijokda: mahsulot sahifasi /product/<raqam>, ro'yxat api.<sayt>/offer, buyurtma api.<sayt>/create.
Mahsulotning sayti va raqami (offer_id) uning manzilidan olinadi, oqim kaliti (stream) mahsulotda saqlanadi.
Bitta raqam bitta mahsulot uchun DUPLICATE_DAYS kun ichida faqat bir marta yuboriladi."""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Callable
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup

from .db import DB
from .scraper import TEST_NAMES, USER_AGENT

log = logging.getLogger("market")

DUPLICATE_DAYS = 7
CACHE_SECONDS = 600  # tanlash sahifasi har ochilganda saytdan qayta so'ramaslik uchun


@dataclass(frozen=True)
class Site:
    key: str
    name: str
    host: str

    @property
    def api(self) -> str:
        return f"https://api.{self.host}"

    @property
    def source(self) -> str:
        return f"sayt:{self.host}"

    def url(self, number: int | str) -> str:
        return f"https://{self.host}/product/{number}"


SITES = {s.key: s for s in (Site("shox", "Shoxmarket", "shoxmarket.uz"), Site("ziyo", "ZiyoMarket", "ziyomarket.uz"), Site("went", "Went", "went.uz"))}
# Mahsuloti ro'yxatdan tanlab qo'shiladigan va narxi API'dan yangilanadigan saytlar (Shoxmarket to'liq import qilinadi: scraper.py)
PICKED = tuple(s for s in SITES.values() if s.key != "shox")
_LINK = re.compile(r"^(?:https?://)?(?:www\.)?(" + "|".join(re.escape(s.host) for s in SITES.values()) + r")/product/(\d{1,8})/?(?:[?#]\S*)?$", re.I)

_STREAM = re.compile(r"^(?:https?://)?(?:www\.)?(" + "|".join(re.escape(s.host) for s in SITES.values()) + r")/link/([\w-]+)/?(?:[?#]\S*)?$", re.I)


class SiteDown(Exception):
    """Sayt mahsulotlar ro'yxatini bermadi yoki chala berdi."""


def parse_link(text: str | None) -> tuple[Site, str] | None:
    """Mahsulot havolasi → (sayt, raqam): went.uz/product/352 → (Went, "352")."""
    m = _LINK.match((text or "").strip())
    return (next(s for s in SITES.values() if s.host == m[1].lower()), m[2]) if m else None


def site_of(product: dict | None) -> Site | None:
    found = parse_link((product or {}).get("source_url"))
    return found[0] if found else None


def offer_id(product: dict | None) -> str | None:
    """Mahsulotning CPA saytdagi raqami: shoxmarket.uz/product/15 → 15."""
    found = parse_link((product or {}).get("source_url"))
    return found[1] if found else None


def stream_key(value: str | None) -> str:
    """Oqim havolasi yoki kaliti → kalit: shoxmarket.uz/link/38nGqrIx → 38nGqrIx. API faqat kalitni qabul qiladi."""
    m = _STREAM.match((value or "").strip())
    return m[2] if m else (value or "").strip()


def stream_url(product: dict | None) -> str | None:
    """Mahsulotning oqim havolasi. Saytga bog'lanmagan yoki oqimi yo'q bo'lsa — None."""
    site, key = site_of(product), stream_key((product or {}).get("stream"))
    return f"https://{site.host}/link/{quote(key, safe='')}" if site and key else None


def order_site(order: dict) -> Site:
    """Yuborilgan buyurtma qaysi saytniki: offer_id «27» — Shoxmarket, «went:27» — Went."""
    return SITES.get(str(order.get("offer_id") or "").partition(":")[0], SITES["shox"])


def problem(product: dict | None) -> str | None:
    """Nega bu mahsulotni CPA saytga yuborib bo'lmaydi (bo'lsa — None)."""
    if not product:
        return "mahsulot tanlanmagan"
    name = f"«{product['name']}»"
    if not offer_id(product):
        return f"{name} CPA saytga bog'lanmagan"
    if not product.get("in_stock", 1):
        return f"{name} tugagan deb belgilangan"
    if not (product.get("stream") or "").strip():
        return f"{name} uchun oqim kiritilmagan"
    if (m := _STREAM.match(product["stream"].strip())) and m[1].lower() != site_of(product).host:
        return f"{name} oqimi boshqa saytniki ({m[1]})"
    return None


def _clean(site: Site, raw: dict) -> dict | None:
    """API'dagi mahsulot → katalogga tayyor ko'rinish. Sinov yoki narxsiz mahsulot — None."""
    title, money = " ".join(str(raw.get("title") or "").split()), raw.get("price") or {}
    price, old = money.get("base_price"), money.get("discount_price")
    if not title or not price or TEST_NAMES.match(title):
        return None
    return {"id": int(raw["id"]), "url": site.url(raw["id"]), "name": title, "price": int(price), "old_price": int(old) if old and old > price else None,
            "description": BeautifulSoup(raw.get("description") or "", "html.parser").get_text(" ", strip=True) if "<" in (raw.get("description") or "")
            else (raw.get("description") or "").strip(),
            "image_url": raw.get("image_url") or "", "stock": raw.get("in_stock") or 0, "commission": money.get("advertiser_price")}


@dataclass
class Sent:
    status: str          # yuborildi | xato | noaniq | takror | yopiq
    message: str         # odam o'qiydigan natija
    market_id: str = ""


class Market:
    def __init__(self, db: DB, api_key: Callable[[str], str], http: httpx.AsyncClient | None = None):
        self.db = db
        self.api_key = api_key  # sayt kaliti (SITES) → API kalit
        self.http = http or httpx.AsyncClient(timeout=12, headers={"User-Agent": USER_AGENT})
        self._cache: dict[str, tuple[float, list[dict]]] = {}

    # --- Saytdagi mahsulotlar ---
    async def _fetch(self, site: Site) -> list[dict]:
        items, page, pages = [], 1, 1
        while page <= pages:
            try:
                data = (await self.http.get(f"{site.api}/offer", params={"page": page, "per_page": 100})).json()
                items += data["data"]
                total, pages = data["pagination"]["total"], data["pagination"]["total_pages"]
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
                raise SiteDown(f"{site.name} javob bermayapti") from e
            page += 1
        if len(items) < total:
            raise SiteDown(f"{site.name} ro'yxatni chala berdi")
        self._cache[site.key] = (time.monotonic(), items)
        return items

    def forget(self) -> None:
        self._cache.clear()

    async def offers(self, site: Site) -> list[dict]:
        at, items = self._cache.get(site.key, (0.0, []))
        if not items or time.monotonic() - at > CACHE_SECONDS:
            items = await self._fetch(site)
        return [o for o in (_clean(site, raw) for raw in items) if o]

    async def add(self, site: Site, numbers: set[int], category: str) -> list[int]:
        """Tanlangan mahsulotlarni katalogga qo'shadi, qo'shilganlarining id'lari. Katalogda borlari qayta qo'shilmaydi."""
        have = {offer_id(p) for p in self.db.list_products() if site_of(p) is site}
        urls = set()
        for o in await self.offers(site):
            if o["id"] in numbers and str(o["id"]) not in have:
                self.db.upsert_scraped(o["url"], o["name"], category, o["price"], o["old_price"], o["description"], o["image_url"], site.source)
                urls.add(o["url"])
        return sorted(p["id"] for p in self.db.list_products() if p.get("source_url") in urls)

    async def refresh(self) -> None:
        """Bog'langan mahsulotlar narxi va holatini saytga tenglaydi. Sayt ishlamasa yoki bo'sh ro'yxat bersa, katalogga tegmaydi."""
        for site in PICKED:
            linked = [p for p in self.db.list_products() if site_of(p) is site]
            if not linked:
                continue
            try:
                raw = await self._fetch(site)
            except SiteDown as e:
                log.warning("%s: narxlar yangilanmadi (%s)", site.name, e)
                continue
            if not raw:
                continue
            listed, offers = {str(r["id"]) for r in raw}, {str(o["id"]): o for o in (_clean(site, r) for r in raw) if o}
            for p in linked:
                number = offer_id(p)
                if o := offers.get(number):
                    self.db.upsert_scraped(p["source_url"], o["name"], p["category"], o["price"], o["old_price"], o["description"], o["image_url"], site.source)
                elif number not in listed and p.get("in_stock"):
                    self.db.set_out_of_site(p["id"])
                    self.db.log("katalog", f"{p['name']}: {site.name} saytidan olib tashlangan, «tugagan» deb belgilandi")

    async def _on_site(self, product: dict) -> bool:
        """Mahsulot sahifasi hali bormi. Sayt javob bermasa — bor deb hisoblaymiz (qarorni saytning o'zi qiladi)."""
        try:
            r = await self.http.get(product["source_url"], follow_redirects=True, timeout=5,
                                    headers={"User-Agent": "Mozilla/5.0 (compatible; SotuvAgentCatalog/1.0)"})
        except httpx.HTTPError:
            return True
        return r.status_code not in (404, 410)

    async def send(self, lead: dict, product: dict | None, name: str, phone: str, who: str, force: bool = False) -> Sent:
        if reason := problem(product):
            return Sent("yopiq", reason)
        site, number = site_of(product), offer_id(product)
        if not self.api_key(site.key):
            return Sent("yopiq", f"{site.name} API kaliti kiritilmagan (panel → Ulanishlar)")
        offer = number if site.key == "shox" else f"{site.key}:{number}"  # raqamlar har saytda 1 dan boshlanadi
        # Band qilish va tekshirish bitta qadamda: ikki kishi birdan bossa ham bitta buyurtma ketadi
        order_id, earlier = self.db.reserve_market_order(lead, product, phone, offer, who, DUPLICATE_DAYS, force)
        if not order_id:
            if earlier["status"] == "noaniq":
                return Sent("takror", "Oldingi yuborishga javob kelmagan. " + site.name + " panelida tekshiring, yo'q bo'lsa «Qayta yuborish»ni bosing")
            return Sent("takror", f"Bu raqam «{product['name']}» uchun allaqachon yuborilgan"
                                  + (f" (#{earlier['market_id']})" if earlier.get("market_id") else ""))
        if not await self._on_site(product):
            self.db.set_out_of_site(product["id"])
            result = Sent("xato", f"mahsulot {site.name} saytidan olib tashlangan, «tugagan» deb belgilandi")
        else:
            result = await self._create(site, product, number, name, phone, order_id)
        self.db.finish_market_order(order_id, result.status, result.market_id, result.message)
        return result

    async def _create(self, site: Site, product: dict, offer: str, name: str, phone: str, order_id: int) -> Sent:
        body = {"api_key": self.api_key(site.key), "stream": stream_key(product["stream"]), "offer_id": offer, "name": name,
                "phone": phone, "lead_id": f"direct-{order_id}"}
        try:
            r = await self.http.post(f"{site.api}/create", data=body)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return Sent("xato", f"{site.name} bilan aloqa yo'q, lid yuborilmadi")
        except httpx.HTTPError as e:  # so'rov ketgan, javob kelmagan — lid yetgan bo'lishi ham mumkin
            log.warning("%s javob bermadi: %s", site.name, type(e).__name__)
            return Sent("noaniq", "javob kelmadi")
        try:
            data = r.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return Sent("xato", f"HTTP {r.status_code}") if 400 <= r.status_code < 500 else Sent("noaniq", f"tushunarsiz javob (HTTP {r.status_code})")
        message = str(data.get("message") or data.get("msg") or "")[:200]
        if data.get("ok") is True or data.get("success") is True:
            inner = data.get("data") if isinstance(data.get("data"), dict) else {}
            return Sent("yuborildi", message, str(data.get("id") or inner.get("order_id") or ""))
        if r.status_code >= 500:
            return Sent("noaniq", message or f"HTTP {r.status_code}")
        return Sent("xato", message or f"HTTP {r.status_code}")
