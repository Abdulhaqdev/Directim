"""Asosiy mantiq: bir nechta Instagram profil, javoblar, lidlar, xotira."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from . import leadcard, media, telegram as tgfmt
from .ai import AI, CommentResult, DMResult, build_knowledge, comment_rules, dm_rules, followup_rules
from .db import DB, MEDIA_TRIES, conv_key, iso, now, parse_iso
from .instagram import IGError, split_text
from .lang import is_cyrillic
from .market import Market, Sent, order_site, problem, site_of, stream_url
from .settings import Config

# AI'ga yuboriladigan oxirgi xabarlar soni (har so'rovda qayta yuboriladi)
HISTORY_MESSAGES = 20
SHARED_CAPTION_CHARS = 900  # narx ko'pincha post matnining oxirida turadi
log = logging.getLogger("logic")

PHONE_RE = re.compile(r"(?<!\d)(?:\+?\s*998[\s\-()]*)?(\d{2})[\s\-()]*(\d{3})[\s\-]*(\d{2})[\s\-]*(\d{2})(?!\d)")


def trivial_comment(text: str) -> bool:
    """Faqat emoji, belgi yoki @belgilashdan iborat komment (masalan «😍😍», «@do'stim»). «+» bunga kirmaydi — u savol."""
    t = text.strip()
    if t.strip("+") == "":
        return False
    return not re.search(r"[^\W_]", re.sub(r"@[\w.]+", "", t))


def extract_phone(text: str | None) -> str | None:
    """Matndan O'zbekiston raqamini topib +998XXXXXXXXX ko'rinishga keltiradi."""
    if not text:
        return None
    for m in PHONE_RE.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if digits.startswith("998"):
            digits = digits[3:]
        if len(digits) == 9:
            return "+998" + digits
    return None


DM_WINDOW = timedelta(hours=23)       # Instagram: mijozning oxirgi xabaridan 24 soat ichida yozish mumkin
SESSION_GAP = timedelta(hours=24)     # shundan ko'p jim tursa — yangi suhbat (hisoblagichlar nolga)
ALERT_COOLDOWN = timedelta(hours=1)
CARD_LIVE = timedelta(days=3)          # shuncha vaqt jim turgan suhbatning lid xabari endi yangilanmaydi
POST_CLUE = timedelta(days=3)          # mahsulotni shu muddat ichidagi reklama, post va xabarlardan qidiramiz
REPLY_GRACE = timedelta(minutes=1)    # shundan ko'p javobsiz qolgan xabarni fon vazifasi qayta ko'radi
COMMENT_RETRY = timedelta(hours=24)   # AI ishlamaganda kelgan komment shu muddat ichida qayta ishlanadi
OUTBOX_TTL = timedelta(hours=48)      # Telegram shuncha vaqt ulanmasa, eski «operator kerak» xabari endi yuborilmaydi
AI_IMAGE_BYTES = 4_500_000           # Claude bitta rasm uchun qabul qiladigan hajm (base64'gacha)
MAX_TRIES = 3                         # AI aynan shu xabarga javob tuza olmasa — necha marta urinamiz
AI_BACKOFF_MAX = 30                   # daqiqa: AI ishlamayotganda qayta urinishlar orasidagi eng uzun tanaffus


@dataclass
class Profile:
    """Bitta Instagram profil va uning sozlamalari."""

    account: dict
    cfg: Config
    ig: object
    posts: list[dict] = field(default_factory=list)

    @property
    def id(self) -> int:
        return self.account["id"]

    @property
    def ig_id(self) -> str:
        return str(self.account.get("ig_user_id") or "")

    @property
    def username(self) -> str:
        return self.account.get("ig_username") or ""

    @property
    def tg_chat(self) -> str | None:
        return self.account.get("tg_chat_id") or None



ECHO_TEXT_TTL = 600  # soniya: shu vaqt ichida kelgan echo matni agentnikimi — tekshiriladi


def _norm_echo(text: str) -> str:
    return " ".join((text or "").split())



SYSTEM_CARD_TYPES = ("template", "fallback")


def _card_text(att: dict) -> str:
    """Karta (template/fallback) ichidagi ko'rinadigan matn: sarlavha, izoh, havola."""
    payload = att.get("payload") or {}
    parts = [payload.get("title"), payload.get("text"), payload.get("url")]
    generic = payload.get("generic") or {}
    for el in (generic.get("elements") or payload.get("elements") or []):
        if isinstance(el, dict):
            parts += [el.get("title"), el.get("subtitle")]
    return " · ".join(str(x).strip() for x in parts if x and str(x).strip())[:300]


def _clicked_ad(referral: dict | None) -> dict | None:
    """Mijoz reklamani bosib yozgan bo'lsa — reklama posti va sarlavhasi (Instagram ref'ni birinchi xabarga qo'shib beradi)."""
    if not referral or referral.get("source") != "ADS":
        return None
    context = referral.get("ads_context_data") or {}
    log.info("Reklamadan kelgan mijoz: reklama %s, post %s", referral.get("ad_id"), context.get("post_id"))
    return {"post_id": str(context.get("post_id") or "") or None, "title": str(context.get("ad_title") or "")[:300], "at": iso()}


def _is_system_card(message: dict) -> bool:
    """Matnsiz, faqat ichi bo'sh karta(lar)dan iborat xabar."""
    atts = message.get("attachments") or []
    if (message.get("text") or "").strip() or not atts:
        return False
    return all(a.get("type") in SYSTEM_CARD_TYPES and not _card_text(a) for a in atts)


class Agent:
    def __init__(self, db: DB, tg, ai: AI | None, ig_factory: Callable[[dict], object], debounce: float = 4.0):
        self.db = db
        self.tg = tg
        self.ai = ai
        self.ig_factory = ig_factory
        self.debounce = debounce
        self.profiles: dict[int, Profile] = {}
        self._pending: dict[str, asyncio.Task] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._pending_images: dict[str, list[str]] = {}
        self.media_dir: Path | None = None  # rasmlar papkasi (main.py beradi); bo'sh bo'lsa rasm saqlanmaydi
        self._media_busy: set[int] = set()
        self.market: Market | None = None    # CPA saytlarga lid yuborish (main.py beradi)
        self.spend = None                     # Claude sarfi hisobi (main.py beradi)
        self._inflight_comments: set[str] = set()
        self._alerts: dict[str, object] = {}
        self._running: set[str] = set()       # javob hozir yozilayotgan dialoglar
        self._rerun: set[str] = set()         # javob paytida yangi xabar kelgan dialoglar
        self._sending: dict[str, int] = {}    # Instagram'ga xabar ketayotgan mijozlar (echo uchun)
        # Yuborilgan matnlar (echo'ni mid bo'yicha topib bo'lmasa: Facebook login'da yuborish va echo mid'lari har xil)
        self._sent_texts: dict[str, list[tuple[float, str]]] = {}
        self._delivered: set[tuple[int, str]] = set()
        self._sending_leads: set[int] = set()          # Telegram'ga hozir ketayotgan lidlar (qayta yuborilmasin)
        self._card_locks: dict[int, asyncio.Lock] = {}  # bitta lid xabarini ikki joydan birdan tahrirlamaslik uchun
        self._product_tried: dict[int, int] = {}        # lid → mahsuloti qaysi xabargacha qidirilgan
        self._tasks: set[asyncio.Task] = set()
        self._ai_fails = 0
        self._ai_retry_at: datetime | None = None   # AI ishlamayapti: shu paytgacha fon vazifalari so'rov yubormaydi
        self.on_main_chat = None  # main.py: asosiy guruh /start bilan o'zgarganda
        self.reload()

    # --- profillar ---
    def reload(self) -> None:
        old_posts = {pid: p.posts for pid, p in self.profiles.items()}
        self.profiles = {}
        for acc in self.db.list_accounts(active_only=True):
            self.profiles[acc["id"]] = Profile(
                account=acc, cfg=Config.from_yaml(acc.get("settings_yaml")), ig=self.ig_factory(acc),
                posts=old_posts.get(acc["id"], []),
            )

    def profile_for_ig(self, ig_id: str | None) -> Profile | None:
        for p in self.profiles.values():
            if ig_id and p.ig_id == str(ig_id):
                return p
        return None

    def products_for(self, profile: Profile) -> list[dict]:
        return self.db.products_of(profile.account)

    def knowledge(self, profile: Profile, with_posts: bool = True) -> str:
        """with_posts=False — komment uchun: o'sha postning matni so'rovga alohida qo'shiladi, qolgan postlar kerak emas."""
        products = self.products_for(profile)
        memory = self.db.memory_for(profile.id, {p["id"] for p in products})
        return build_knowledge(profile.account.get("business_text") or "", products, memory,
                               profile.posts if with_posts else [])

    async def refresh_posts(self, profile: Profile | None = None) -> None:
        for p in [profile] if profile else list(self.profiles.values()):
            if not p.account.get("ig_token") or not p.ig_id:
                continue  # Instagram hali ulanmagan
            try:
                p.posts = await p.ig.recent_media(limit=25)
                log.info("%s: postlar yangilandi (%d)", p.username, len(p.posts))
            except Exception as e:  # noqa: BLE001
                log.warning("%s: postlarni olishda xato: %s", p.username, e)

    def ai_state(self, account: dict) -> tuple[str, str]:
        """AI bu profilda aslida kimga javob beryapti: (kalit, paneldagi yozuv)."""
        profile = self.profiles.get(account["id"])
        testers = profile.cfg.get("test_rejimi.usernamelar", []) if profile else []
        testing = bool(profile) and profile.cfg.get("test_rejimi.yoqilgan", False)
        if not profile or not account.get("ai_on", 1) or (testing and not testers):
            return "off", "AI jim turibdi"
        if testing:
            return "test", "AI faqat test akkauntlarga"
        if not profile.cfg.get("direct.yoqilgan", True):
            return "comments", "AI faqat kommentlarga"
        return "on", "AI javob beryapti"

    def _answers(self, profile: Profile, conv: dict) -> bool:
        """Shu suhbatga Direct'da AI javob berishi mumkinmi."""
        return bool(profile.cfg.get("direct.yoqilgan", True)) and self._allowed(profile, conv.get("username")) and self.ai_active(conv)

    def _allowed(self, profile: Profile, username: str | None) -> bool:
        if not profile.account.get("ai_on", 1):
            return False
        if not profile.cfg.get("test_rejimi.yoqilgan", False):
            return True
        allowed = {u.lower().lstrip("@") for u in profile.cfg.get("test_rejimi.usernamelar", []) or []}
        return bool(username) and username.lower() in allowed

    def ai_active(self, conv: dict) -> bool:
        if not conv.get("ai_enabled"):
            return False
        paused = parse_iso(conv.get("paused_until"))
        return not (paused and paused > now())

    def _pause(self, profile: Profile, conv_id: str) -> float:
        hours = float(profile.cfg.get("operator_yozsa_ai_toxtash_soat", 12))
        self.db.update_conv(conv_id, paused_until=iso(now() + timedelta(hours=hours)), reply_due=None, reply_tries=0)
        return hours

    # --- AI holati ---
    def reset_ai_backoff(self) -> None:
        self._ai_fails, self._ai_retry_at = 0, None

    def _ai_usable(self) -> bool:
        return self.ai is not None and (self._ai_retry_at is None or now() >= self._ai_retry_at)

    def _note_ai(self, result) -> None:
        """Har bir AI javobidan keyin: xizmat ishlamasa tanaffus uzayib boradi (1, 2, 4 … 30 daqiqa)."""
        if result is not None:
            self.reset_ai_backoff()
        elif self.ai.unavailable and self._ai_usable():
            self._ai_retry_at = now() + timedelta(minutes=min(2 ** self._ai_fails, AI_BACKOFF_MAX))
            self._ai_fails = min(self._ai_fails + 1, 10)

    def _chat(self, profile: Profile | None) -> str:
        return self.tg.resolve(profile.tg_chat if profile else None)

    # --- Guruhdagi topiclar ---
    def topic_choice(self, account: dict) -> str:
        """Profil lidlari qaysi topicka tushadi: "tur" (xabar turi bo'yicha) yoki "p<id>" (shu profilning topigi).
        Tanlanmagan bo'lsa: umumiy guruhda profilning o'z topigi, alohida guruhda standart topiclar."""
        chat = self.tg.resolve(account.get("tg_chat_id"))
        choice = account.get("tg_topic") or ""
        if choice == "tur" or any(choice == f"p{a['id']}" and self.tg.resolve(a.get("tg_chat_id")) == chat for a in self.db.list_accounts()):
            return choice
        return f"p{account['id']}" if account.get("id") and chat == self.tg.resolve() else "tur"

    def topic(self, account: dict, kind: str) -> str:
        """Xabar turi (TOPICS kaliti) → topic kaliti. Profil topigida faqat lidlar, mijozga javob kutayotganlar «Javobsiz savollar» da."""
        choice = self.topic_choice(account)
        return kind if choice == "tur" else tgfmt.SHARED.get(kind, choice)

    def topic_plan(self, chat_id: str) -> dict[str, tuple]:
        """Guruhda kerak bo'ladigan topiclar: avval profillarniki, keyin standartlari."""
        accounts = self.db.list_accounts()
        used = {self.topic(a, kind) for a in accounts for kind in tgfmt.TOPICS
                if self.tg.resolve(a.get("tg_chat_id")) == self.tg.resolve(chat_id)} | {"tizim"}
        own = {f"p{a['id']}": (tgfmt.profile_topic(a), tgfmt.TOPIC_COLORS[a["id"] % len(tgfmt.TOPIC_COLORS)]) for a in accounts}
        return {k: v for k, v in {**own, **tgfmt.TOPICS}.items() if k in used}

    async def alert(self, profile: Profile | None, key: str, text: str) -> None:
        """Muammo haqida Telegram'ga xabar (bir xil muammo — soatiga ko'pi bilan bir marta)."""
        full_key = f"{profile.id if profile else 0}:{key}"
        last = self._alerts.get(full_key)
        if last and now() - last < ALERT_COOLDOWN:  # type: ignore[operator]
            return
        self._alerts[full_key] = now()
        name = f"{profile.account.get('name')} (@{profile.username})" if profile else "Tizim"
        await self.tg.send(f"⚠️ <b>{tgfmt.esc(name)}</b>\n{tgfmt.esc(text)}", profile.tg_chat if profile else None, topic="tizim")
        self.db.log("xato", text, profile.id if profile else None)

    async def _ig_failed(self, profile: Profile, e: Exception, action: str) -> None:
        if isinstance(e, IGError) and e.token_problem:
            await self.alert(profile, "token", "Instagram token ishlamayapti — agent javob yubora olmayapti. "
                                               "Panel → Profillar → yangi token kiriting va «Tekshirish va ulash».")
        else:
            await self.alert(profile, f"ig:{action}", f"Instagram xatosi ({action}): {str(e)[:300]}")

    def spawn(self, coro) -> asyncio.Task:
        """Fon vazifasi (havolasi saqlanadi — garbage collector o'chirib yubormaydi)."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _note_sent(self, igsid: str, text: str) -> None:
        """Agent yuborayotgan matn bo'laklarini eslab qoladi (echo'ni matn bo'yicha tanish uchun)."""
        cutoff = time.monotonic() - ECHO_TEXT_TTL
        items = [x for x in self._sent_texts.get(igsid, []) if x[0] >= cutoff]
        items += [(time.monotonic(), _norm_echo(part)) for part in split_text(text)]
        self._sent_texts[igsid] = items[-20:]

    def _take_sent_text(self, igsid: str, text: str | None) -> bool:
        """Echo matni agent yaqinda yuborgan matnga mos kelsa — True (moslik bir marta ishlatiladi)."""
        if not text:
            return False
        key, cutoff = _norm_echo(text), time.monotonic() - ECHO_TEXT_TTL
        items = self._sent_texts.get(igsid, [])
        for i, (t, sent) in enumerate(items):
            if t >= cutoff and sent == key:
                del items[i]
                return True
        return False

    @contextmanager
    def _sending_to(self, igsid: str):
        """Shu mijozga xabar ketayotgan payt. Direct va komment javobi bir vaqtda ketishi mumkin — sanab boriladi."""
        self._sending[igsid] = self._sending.get(igsid, 0) + 1
        try:
            yield
        finally:
            self._sending[igsid] -= 1
            if self._sending[igsid] <= 0:
                self._sending.pop(igsid)

    async def send_dm(self, profile: Profile, igsid: str, text: str) -> list[str]:
        """Direct'ga yuborish: har bir mid darhol eslab qolinadi, yuborish paytida echo kutiladi."""
        self._note_sent(igsid, text)
        with self._sending_to(igsid):
            return await profile.ig.send_dm(igsid, text, on_sent=self.db.remember_sent)

    async def send_operator_message(self, conv_id: str, text: str) -> bool:
        """Paneldan operator xabari: yuboriladi, bir marta saqlanadi, AI vaqtincha jim turadi."""
        conv = self.db.get_conv(conv_id)
        profile = self.profiles.get(conv["account_id"]) if conv else None
        if not conv or not profile or not text.strip():
            return False
        try:
            mids = await self.send_dm(profile, conv["igsid"], text.strip())
        except IGError as e:
            await self._ig_failed(profile, e, "operator xabari")
            return False
        self.db.add_message(conv_id, "operator", text.strip(), "dm", mids[0] if mids else None)
        self._pause(profile, conv_id)
        await self._lead_if_silent(profile, conv_id)
        return True

    async def _is_own_echo(self, mid: str | None, igsid: str | None, text: str | None = None) -> bool:
        def known() -> bool:
            return (self.db.is_our_mid(mid) or bool(mid and self.db.has_mid(mid))
                    or bool(igsid and self._take_sent_text(igsid, text)))
        if known():
            return True
        # Echo yuborish tugashidan oldin kelishi mumkin — biroz kutib qayta tekshiramiz
        for _ in range(20):
            if igsid not in self._sending:
                break
            await asyncio.sleep(0.25)
        if known():
            return True
        await asyncio.sleep(0.5)
        return known()

    def dm_window_open(self, conv_id: str) -> bool:
        """Direct'da mijozga yozish mumkinmi (mijoz Direct'da oxirgi 24 soatda yozganmi)."""
        last = parse_iso(self.db.last_dm_user_at(conv_id))
        return bool(last) and now() - last <= DM_WINDOW

    # --- webhook ---
    async def handle_webhook(self, payload: dict) -> None:
        if payload.get("object") not in ("instagram", "page"):
            return
        for entry in payload.get("entry", []):
            profile = self.profile_for_ig(entry.get("id"))
            if profile is None:
                log.warning("Noma'lum Instagram akkaunt: %s (panelda profil qo'shing)", entry.get("id"))
                continue
            for event in entry.get("messaging", []) or []:
                try:
                    await self.handle_messaging(profile, event)
                except Exception:  # noqa: BLE001
                    log.exception("Direct hodisasida xato")
            for change in entry.get("changes", []) or []:
                if change.get("field") == "comments":
                    try:
                        await self.handle_comment(profile, change.get("value", {}))
                    except Exception:  # noqa: BLE001
                        log.exception("Komment hodisasida xato")

    # --- Direct ---
    async def handle_messaging(self, profile: Profile, event: dict) -> None:
        message = event.get("message")
        if not message or message.get("is_deleted") or message.get("is_unsupported"):
            return
        sender = (event.get("sender") or {}).get("id")
        recipient = (event.get("recipient") or {}).get("id")
        mid = message.get("mid")

        if message.get("is_echo") or sender == profile.ig_id:
            if not recipient or await self._is_own_echo(mid, recipient, message.get("text")):
                return
            # Operator Instagram ilovasidan qo'lda yozdi — AI shu dialogda vaqtincha to'xtaydi
            conv = self.db.ensure_conv(profile.id, recipient)
            msg_id = self.db.add_message(conv["id"], "operator", message.get("text") or "[media]", "dm", mid)
            self._keep_media(msg_id, message)
            hours = self._pause(profile, conv["id"])
            self.db.log("operator", f"{conv.get('username') or recipient}: qo'lda yozildi, AI {hours:g} soat jim", profile.id)
            await self._lead_if_silent(profile, conv["id"])
            return

        if not sender or (mid and self.db.has_mid(mid)):
            return
        if _is_system_card(message):
            return  # Instagram'ning o'zi qo'shgan bo'sh karta (masalan raqam yozilganda) — mijoz xabari emas
        conv = self.db.get_conv(conv_key(profile.id, sender))
        if conv is None or not conv.get("username"):
            info = await profile.ig.get_user(sender)
            if mid and self.db.has_mid(mid):
                return  # kutish paytida shu xabarning takroriy nusxasi yozib bo'lingan
            conv = self.db.ensure_conv(profile.id, sender, info.get("username"), info.get("name"))

        last_dm = parse_iso(self.db.last_dm_user_at(conv["id"]))
        if last_dm and now() - last_dm > SESSION_GAP and (conv.get("ai_replies") or conv.get("handoff_sent") or conv.get("lead_sent")):
            # Qaytgan mijoz — yangi suhbat: yangi buyurtma = yangi lid. Eski raqam eslatma sifatida qoladi.
            lead = dict(conv.get("lead_data") or {})
            old_phone = conv.get("phone") or lead.get("oldingi_telefon")
            lead = {"oldingi_telefon": old_phone} if old_phone else {}
            self.db.update_conv(conv["id"], ai_replies=0, handoff_sent=0, followups_sent=0, lead_sent=0,
                                phone=None, lead_data=lead)
            conv = self.db.get_conv(conv["id"])

        text, source = self._describe_message(message)
        msg_id = self.db.add_message(conv["id"], "user", text, source, mid)
        self._keep_media(msg_id, message)
        images = [(a.get("payload") or {}).get("url") for a in message.get("attachments", []) or [] if a.get("type") == "image"]
        if images:
            self._pending_images.setdefault(conv["id"], []).extend(u for u in images if u)

        if ad := _clicked_ad(message.get("referral") or event.get("referral")):
            self.db.update_conv(conv["id"], ad=json.dumps(ad, ensure_ascii=False))

        phone = extract_phone(message.get("text"))
        if phone and phone != conv.get("phone"):
            # Yangi yoki tuzatilgan raqam
            self.db.update_conv(conv["id"], phone=phone)

        if self._answers(profile, conv):
            self._schedule_reply(conv["id"])
        else:
            await self._silent_lead(profile, conv["id"], text)

    async def _lead_if_silent(self, profile: Profile, conv_id: str) -> None:
        """AI javobini kutib turgan raqam, AI jim bo'lib qolsa, yo'qolmasin. Javob hozir yozilayotgan bo'lsa — _run_reply o'zi tekshiradi."""
        if conv_id not in self._running and not self._answers(profile, self.db.get_conv(conv_id)):
            self.db.update_conv(conv_id, reply_due=None, reply_tries=0)
            await self._silent_lead(profile, conv_id)

    async def _silent_lead(self, profile: Profile, conv_id: str, text: str = "") -> None:
        """AI javob bermayotganda ham (AI o'chirilgan, test rejimi, operator gaplashyapti, chegara tugagan) raqam qoldirgan mijoz lid bo'ladi."""
        conv = self.db.get_conv(conv_id)
        phone = extract_phone(text) or (None if conv.get("lead_sent") else conv.get("phone"))
        if not phone:
            return
        if conv.get("lead_sent"):
            old = conv.get("lead_data") or {}
            if phone != old.get("phone"):
                self.db.update_conv(conv_id, lead_data={**old, "phone": phone})
                await self._update_lead(profile, conv, {**old, "phone": phone}, "dm")
            return
        lead = {**(conv.get("lead_data") or {}), "phone": phone, "temperature": "issiq", "lead_reason": "raqam qoldirdi",
                "summary": "AI jim turganda yozdi, javob berilmagan. Suhbatni panelda o'qing."}
        self.db.update_conv(conv_id, lead_sent=1, lead_data=lead)  # avval belgilanadi: ikkita xabar birdan kelsa ham bitta lid
        await self.send_lead(profile, {**conv, "phone": phone}, lead, "dm")
        self.db.log("lid", f"{conv.get('username') or conv['igsid']}: {phone} (AI jim rejimda)", profile.id)

    # --- Rasmlar (panelda ko'rsatish uchun) ---
    def _keep_media(self, message_id: int, message: dict) -> None:
        if self.media_dir is None:
            return
        for att in media.attachments_of(message):
            self.spawn(self._save_media(self.db.add_media(message_id, **att)))

    async def _shared_post(self, profile: Profile, row: dict) -> dict | None:
        """Mijoz ulashgan post bizniki bo'lsa — havolasi va muqovasi. {} — begona post, None — keyinroq urinish kerak."""
        info = await profile.ig.post_info(row["post_id"]) if row["post_id"] else {}
        if info is None or info.get("permalink") or not row["title"]:
            return info
        own = next((p for p in profile.posts if media.same_caption(p.get("caption"), row["title"])), None)
        if not own:
            try:
                own = next((p for p in await profile.ig.recent_media(limit=100) if media.same_caption(p.get("caption"), row["title"])), None)
            except Exception:  # noqa: BLE001 — havola topilmasa ham karta matni bilan ko'rinadi
                own = None
        info = await profile.ig.post_info(own["id"]) if own else {}
        return {**info, "own_id": own["id"]} if info else info

    async def _save_media(self, media_id: int) -> bool:
        row = self.db.get_media(media_id)
        profile = self.profiles.get(self.db.media_account(media_id))
        if not row or row["file"] or not profile or self.media_dir is None or media_id in self._media_busy:
            return False
        self._media_busy.add(media_id)
        try:
            info = await self._shared_post(profile, row) if row["kind"] != "image" else {}
            if info is None:
                self.db.update_media(media_id, tries=row["tries"] + 1)
                return False
            link = info["permalink"] if media.is_instagram_link(info.get("permalink")) else None
            if link:  # AI javobi rasm yuklanishini kutmasin: post bizniki ekani darhol yoziladi
                self.db.update_media(media_id, tries=row["tries"], link=link, post_id=info.get("own_id"))
            data = await profile.ig.fetch_media(info.get("thumbnail_url") or row["url"])
            ext = media.image_ext(data or b"")
            if not ext:  # b"" — rasm emas (video), qayta urinish foydasiz
                self.db.update_media(media_id, tries=MEDIA_TRIES if data == b"" else row["tries"] + 1)
                return False
            name = await asyncio.to_thread(media.save, self.media_dir, data, ext)
            self.db.update_media(media_id, file=name)
            return True
        finally:
            self._media_busy.discard(media_id)

    async def retry_media(self) -> int:
        """Yuklanmay qolgan rasmlar (Instagram javob bermagan yoki server o'chib qolgan)."""
        return sum([await self._save_media(r["id"]) for r in self.db.pending_media()])

    @staticmethod
    def _describe_message(message: dict) -> tuple[str, str]:
        text = (message.get("text") or "").strip()
        source, notes = "dm", []
        if (message.get("reply_to") or {}).get("story"):
            source = "story"
            notes.append("[Mijoz story'ga javob yozdi]")
        labels = {"image": "rasm", "audio": "ovozli xabar", "video": "video", "share": "post", "ig_reel": "reels",
                  "story_mention": "story belgisi", "ig_post": "post", "ephemeral": "bir marta ko'riladigan rasm"}
        for att in message.get("attachments", []) or []:
            if att.get("type") in SYSTEM_CARD_TYPES:
                card = _card_text(att)
                if card:
                    notes.append(f"[Mijoz karta yubordi: {card}]")
                continue
            notes.append(f"[Mijoz {labels.get(att.get('type'), att.get('type'))} yubordi]")
        return " ".join(notes + ([text] if text else [])).strip() or "[bo'sh xabar]", source

    def _schedule_reply(self, conv_id: str) -> None:
        """Mijoz ketma-ket bir nechta xabar yozsa, hammasiga bitta javob.
        Javob allaqachon yozilayotgan bo'lsa — uni uzmaymiz, tugagach qayta ko'rib chiqamiz.
        reply_due bazada turadi: AI ishlamasa yoki server o'chib qolsa, retry_replies keyin javob beradi."""
        self.db.update_conv(conv_id, reply_due=iso())
        if conv_id in self._running:
            self._rerun.add(conv_id)
            return
        old = self._pending.get(conv_id)
        if old and not old.done():
            old.cancel()  # hali kutish (sleep) yoki navbatda — hech narsa yuborilmagan
        self._pending[conv_id] = self.spawn(self._delayed_reply(conv_id))

    async def _delayed_reply(self, conv_id: str, tail: str | None = None) -> None:
        try:
            await asyncio.sleep(self.debounce)
            lock = self._locks.setdefault(conv_id, asyncio.Lock())
            await lock.acquire()
        except asyncio.CancelledError:
            return
        await self._run_reply(conv_id, lock, tail)

    async def _run_reply(self, conv_id: str, lock: asyncio.Lock, tail: str | None = None) -> DMResult | None:
        """lock allaqachon olingan bo'lishi kerak — shu yerda bo'shatiladi."""
        self._running.add(conv_id)
        result = None
        late: list[str] = []
        try:
            start_id = self.db.max_message_id(conv_id)
            result = await asyncio.shield(self.reply(conv_id, tail_user=tail))
            if conv_id in self._rerun:
                late = self.db.user_texts_after(conv_id, start_id)
        except Exception:  # noqa: BLE001
            log.exception("Javob berishda xato")
            await self._reply_failed(conv_id)
        finally:
            self._running.discard(conv_id)
            self._rerun.discard(conv_id)
            lock.release()
        if late:
            # Javob yozilayotganda mijoz yana yozdi — endi o'shalarga javob beramiz
            conv = self.db.get_conv(conv_id)
            if conv and self.ai_active(conv):
                self.db.update_conv(conv_id, reply_due=iso())
                self._pending[conv_id] = self.spawn(self._delayed_reply(conv_id, tail="\n".join(late)))
                return result
        if (conv := self.db.get_conv(conv_id)) and (profile := self.profiles.get(conv["account_id"])):
            await self._lead_if_silent(profile, conv_id)
        return result

    async def _reply_failed(self, conv_id: str) -> None:
        """Xizmat ishlayapti, lekin aynan shu dialogga javob chiqmayapti. Bir necha urinishdan keyin operatorga."""
        conv = self.db.get_conv(conv_id)
        if not conv or not conv.get("reply_due"):
            return
        tries = (conv.get("reply_tries") or 0) + 1
        if tries < MAX_TRIES:
            self.db.update_conv(conv_id, reply_tries=tries)
            return
        self.db.update_conv(conv_id, reply_due=None, reply_tries=0, handoff_sent=1)
        profile = self.profiles.get(conv["account_id"])
        if profile:
            await self._silent_lead(profile, conv_id)
            last = self.db.history(conv_id, 1)
            await self._handoff(profile, conv, "AI bu xabarga javob tuza olmadi", last[-1]["text"] if last else "")

    async def retry_replies(self) -> int:
        """Javobsiz qolgan mijozlarga javob beradi (AI ishlamagan yoki server qayta ishga tushgan bo'lsa)."""
        sent = 0
        for row in self.db.due_replies(iso(now() - REPLY_GRACE)):
            if not self._ai_usable():
                break
            conv_id = row["id"]
            pending = self._pending.get(conv_id)
            if conv_id in self._running or (pending and not pending.done()):
                continue
            lock = self._locks.setdefault(conv_id, asyncio.Lock())
            await lock.acquire()
            pending = self._pending.get(conv_id)
            if pending and not pending.done():  # navbat kutguncha mijoz yana yozdi — o'sha vazifa hammasiga javob beradi
                lock.release()
                continue
            conv = self.db.get_conv(conv_id)
            profile = self.profiles.get(conv["account_id"]) if conv else None
            wanted = conv and conv.get("reply_due") and profile and self._answers(profile, conv) and self.dm_window_open(conv_id)
            if not wanted:
                lock.release()
                self.db.update_conv(conv_id, reply_due=None, reply_tries=0)
                if conv and profile:
                    await self._silent_lead(profile, conv_id)
                continue
            if await self._run_reply(conv_id, lock):
                sent += 1
        return sent

    async def flush(self) -> None:
        """Testlar uchun: barcha kutilayotgan javoblar va fon vazifalari tugaguncha kutish."""
        for _ in range(50):
            tasks = [t for t in self._pending.values() if not t.done()] + [t for t in self._tasks if not t.done()]
            if not tasks:
                return
            await asyncio.gather(*tasks, return_exceptions=True)

    def _saved_images(self, conv_id: str) -> list[tuple[str, str]]:
        """Javob kutayotgan rasmlar diskdan: AI yoki server ishlamay turganda kelganlari ham ko'rinsin."""
        out = []
        for name in self.db.unanswered_images(conv_id) if self.media_dir else []:
            path = self.media_dir / name
            if path.is_file() and path.stat().st_size <= AI_IMAGE_BYTES and (kind := media.TYPES.get(path.suffix.lstrip("."))):
                out.append((kind, base64.standard_b64encode(path.read_bytes()).decode()))
        return out

    def _build_messages(self, conv: dict, images: list[tuple[str, str]], extra_note: str | None,
                        tail_user: str | None = None) -> list[dict]:
        msgs: list[dict] = []
        shared = self.db.media_by_message(conv["id"])
        for r in self.db.history(conv["id"], limit=HISTORY_MESSAGES):
            role = "user" if r["role"] == "user" else "assistant"
            text = f"[Operator yozdi] {r['text']}" if r["role"] == "operator" else r["text"]
            text = "\n".join([text] + [self._post_note(conv, m) for m in shared.get(r["id"], []) if m["kind"] != "image"])
            if msgs and msgs[-1]["role"] == role:
                msgs[-1]["content"][0]["text"] += "\n" + text
            else:
                msgs.append({"role": role, "content": [{"type": "text", "text": text}]})
        while msgs and msgs[0]["role"] != "user":
            msgs.pop(0)
        if not msgs:
            return []
        if msgs[-1]["role"] != "user":
            text = (f"[Oldingi javobing yozilayotganda mijoz yana yozgan edi]\n{tail_user}" if tail_user
                    else "[Mijoz hali yangi xabar yozmadi]")
            msgs.append({"role": "user", "content": [{"type": "text", "text": text}]})
        for media_type, data in images[:3]:
            msgs[-1]["content"].insert(0, {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}})
        state = self._state_note(conv) + self._alphabet_note(msgs) + (f"\n{extra_note}" if extra_note else "")
        msgs.append({"role": "system", "content": state})  # o'zgaruvchan holat — kesh prefiksini buzmaydi
        return msgs

    def _post_note(self, conv: dict, m: dict) -> str:
        """Ulashilgan post haqida AI uchun izoh: kimniki, qaysi mahsulot, matni."""
        name = "reels" if m["kind"] == "reels" else "post"
        caption = " ".join((m["title"] or "").split())[:SHARED_CAPTION_CHARS] or "(yo'q)"
        if not m["link"]:
            return f"[Ulashilgan {name}: bizniki ekani tasdiqlanmagan. Matni: «{caption}»]"
        profile = self.profiles.get(conv["account_id"])
        linked = [p for p in self.products_for(profile) if m["post_id"] in p["post_ids"]] if profile else []
        about = f" Bog'langan mahsulot: {', '.join(f'#{p['id']} «{p['name']}»' for p in linked)}." if linked else ""
        return f"[Ulashilgan {name}: bizning {name}.{about} Matni: «{caption}»]"

    @staticmethod
    def _alphabet_note(msgs: list[dict]) -> str:
        """Mijozning oxirgi o'zi yozgan gapi qaysi alifboda (qavs ichidagi izohlar hisobga olinmaydi)."""
        for m in reversed(msgs):
            for block in reversed(m["content"]) if m["role"] == "user" else []:
                for line in reversed(re.sub(r"\[[^\]]*\]", "", block.get("text", "")).splitlines()):
                    if sum(c.isalpha() for c in line) < 3:
                        continue
                    if is_cyrillic(line):
                        return "\n- Mijoz KIRILLda yozyapti: `reply` ni ham faqat kirillda yoz (gapi o'zbekcha bo'lsa o'zbek kirill, aniq ruscha bo'lsa ruscha)."
                    return "\n- Mijoz LOTINda yozyapti: `reply` ni lotinda yoz."
        return ""

    @staticmethod
    def _state_note(conv: dict) -> str:
        lead = conv.get("lead_data") or {}
        lines = ["Dialog holati:",
                 f"- Telefon raqam: {'olingan (' + conv['phone'] + ')' if conv.get('phone') else 'hali olinmagan'}"]
        if conv.get("name"):
            lines.append(f"- Mijozning Instagram'dagi ismi: {conv['name']}")
        if not conv.get("phone") and lead.get("oldingi_telefon"):
            lines.append(f"- Mijoz avvalgi buyurtmada {lead['oldingi_telefon']} raqamini qoldirgan. Buyurtma qilmoqchi bo'lsa, "
                         "shu raqamga bog'lanishni so'rab tasdiqlat; tasdiqlasa `phone` ga shu raqamni yoz.")
        for key, label in (("interest", "Qiziqish"), ("for_whom", "Kim uchun"), ("region", "Viloyat")):
            if lead.get(key):
                lines.append(f"- {label}: {lead[key]}")
        if not conv.get("ai_replies"):
            lines.append("- Bu dialogdagi birinchi javobing.")
        return "\n".join(lines)

    async def reply(self, conv_id: str, extra_note: str | None = None, source: str = "dm", force: bool = False,
                    tail_user: str | None = None) -> DMResult | None:
        """force=True — egasining javobini yetkazish: pauza va javoblar chegarasini chetlab o'tadi
        (lekin panelda AI o'chirilgan bo'lsa — yo'q)."""
        conv = self.db.get_conv(conv_id)
        profile = self.profiles.get(conv["account_id"]) if conv else None
        if not conv or not profile or self.ai is None or not conv.get("ai_enabled"):
            return None
        if not force and not self._answers(profile, conv):
            return None

        max_replies = int(profile.cfg.get("agent.max_javoblar", 10))
        if conv.get("ai_replies", 0) >= max_replies and not force:
            if source == "followup":
                return None  # eslatma uchun "operator kerak" deb yolg'on signal bermaymiz
            await self._silent_lead(profile, conv_id)
            if not conv.get("handoff_sent"):
                last = self.db.history(conv_id, 1)
                await self._handoff(profile, conv, f"AI {max_replies} ta javob chegarasiga yetdi", last[-1]["text"] if last else "")
                self.db.update_conv(conv_id, handoff_sent=1)
            self.db.update_conv(conv_id, reply_due=None, reply_tries=0)
            return None

        images, urls = [], []
        if profile.cfg.get("direct.rasm_tushunish", True):
            urls = self._pending_images.pop(conv_id, [])
            images = self._saved_images(conv_id)
            if len(images) < len(urls):  # hali diskka yozilmaganlari bor
                images = [img for img in [await profile.ig.download_image(url) for url in urls] if img] or images

        messages = self._build_messages(conv, images, extra_note, tail_user)
        if not messages:
            return None
        result = await self.ai.dm_reply(self.knowledge(profile), dm_rules(profile.cfg, profile.username), messages)
        self._note_ai(result)
        if result is None:
            if urls:  # keyingi urinishda rasm ham ko'rinsin
                self._pending_images[conv_id] = urls + self._pending_images.get(conv_id, [])
            await self.alert(profile, "ai", f"AI javob bermadi ({self.ai.last_error or 'nomaʼlum xato'}). "
                                            f"Mijoz: @{conv.get('username') or conv['igsid']} javob kutmoqda, AI tiklangach o'zi yozadi.")
            if source == "dm" and not self.ai.unavailable:
                await self._reply_failed(conv_id)
            return None
        # Yuborishdan OLDIN belgilanadi: yuborish yarmida uzilsa ham mijozga bir xil javob ikki marta ketmaydi
        self.db.update_conv(conv_id, reply_due=None, reply_tries=0)
        await self._apply_dm_result(profile, conv, result, source)
        return result

    async def _apply_dm_result(self, profile: Profile, conv: dict, result: DMResult, source: str) -> None:
        conv_id = conv["id"]
        last_user = next((m["text"] for m in reversed(self.db.history(conv_id, 10)) if m["role"] == "user"), "")
        phone = conv.get("phone") or extract_phone(last_user) or extract_phone(result.phone)
        new_phone = bool(phone) and not conv.get("lead_sent")

        lead = dict(conv.get("lead_data") or {})
        for key in ("name", "interest", "for_whom", "region", "product_id"):
            value = getattr(result, key)
            if value and value != lead.get(key):
                lead[key] = value
        lead["summary"] = result.summary

        reply_text = (result.reply or "").strip()
        if new_phone:
            confirm = profile.cfg.get("sotuv.raqam_tasdiq_matni", "✅ Raqamingiz qabul qilindi\n📞 Tez orada siz bilan bog'lanamiz")
            if is_cyrillic(last_user):
                confirm = profile.cfg.get("sotuv.raqam_tasdiq_matni_kirill", confirm)
            reply_text = f"{reply_text}\n\n{confirm}".strip()

        updates: dict = {"lead_data": lead}
        if phone:
            updates["phone"] = phone
        fresh = {**conv, **updates}
        lead_id = None
        if phone:
            lead["phone"] = phone
        if new_phone:
            lead["temperature"] = result.temperature
            lead["lead_reason"] = result.lead_reason
            # Lid Direct javobidan OLDIN bazaga yoziladi: Instagram xato bersa yoki server o'chib qolsa ham raqam yo'qolmaydi.
            # Telegram'ga javobdan keyin ketadi, shunda holati birdaniga to'g'ri chiqadi.
            lead_id = self._add_lead(profile, fresh, lead, source)
            updates["lead_sent"] = 1
        self.db.update_conv(conv_id, **updates)

        try:
            if reply_text:
                try:
                    mids = await self.send_dm(profile, conv["igsid"], reply_text)
                except IGError as e:
                    await self._ig_failed(profile, e, "Direct javob")
                    mids = None
                if mids is not None:
                    self.db.add_message(conv_id, "assistant", reply_text, source, mids[0] if mids else None)
                    self.db.update_conv(conv_id, ai_replies=conv.get("ai_replies", 0) + 1)
        finally:
            if lead_id:
                msg_id = await self._deliver_lead(lead_id)
                self.db.log("lid", f"{conv.get('username') or conv['igsid']}: {phone}" + ("" if msg_id else " (Telegram'ga ketmadi, qayta urinadi)"),
                            profile.id)
            elif conv.get("lead_sent") and lead != (conv.get("lead_data") or {}):
                await self._update_lead(profile, fresh, lead, source)

        if result.unknown_question:
            await self.ask_owner(profile, result.unknown_question, result.product_id, fresh)

        if result.needs_human and profile.cfg.get("sotuv.operatorga_uzatish", True):
            await self._handoff(profile, fresh, result.handoff_reason or "Mijoz operator so'radi", last_user)
            self._pause(profile, conv_id)
            self.db.update_conv(conv_id, handoff_sent=1)
            self.db.log("operator", f"{conv.get('username') or conv['igsid']}: operatorga uzatildi", profile.id)

    async def _handoff(self, profile: Profile, conv: dict, reason: str, last_text: str) -> None:
        """«Operator kerak» xabari. Telegram ishlamasa navbatga yoziladi — mijoz e'tiborsiz qolmasin."""
        text = tgfmt.handoff_message(profile.account, conv, reason, last_text)
        buttons = tgfmt.handoff_buttons(conv["id"])
        if not await self.tg.send(text, profile.tg_chat, buttons=buttons, topic=self.topic(profile.account, "operator")):
            self.db.add_outbox(profile.id, text, buttons)

    async def flush_outbox(self) -> int:
        sent = 0
        for row in self.db.outbox(since=iso(now() - OUTBOX_TTL)):
            account = self.db.get_account(row["account_id"]) or {}
            chat = self.tg.resolve(account.get("tg_chat_id"))
            if not self.tg.ready(chat):
                continue
            if not await self.tg.send(row["text"], chat, buttons=row["buttons"],
                                      topic=self.topic(account, "operator")):
                break
            self.db.delete_outbox(row["id"])
            sent += 1
        return sent

    # --- Javobsiz savol → egasiga → xotira ---
    async def ask_owner(self, profile: Profile, question: str, product_id: int | None, conv: dict | None) -> None:
        product = self.db.get_product(product_id) if product_id else None
        gap, is_new = self.db.add_gap(profile.id, question, product["id"] if product else None, conv["id"] if conv else None)
        if not gap:
            return
        if gap["status"] == "javob_berildi" and conv and gap.get("answer"):
            # Javob allaqachon bor — mijozga darhol yetkazamiz (joriy javob tugagach)
            key = (gap["id"], conv["id"])
            if key not in self._delivered:
                self._delivered.add(key)
                self.spawn(self._deliver_answer(conv["id"], gap["question"], gap["answer"]))
            return
        if gap["status"] == "e'tiborsiz":
            self.db.set_gap(gap["id"], None, "kutilmoqda")  # yana so'rashdi — qayta ochamiz
            is_new = True
        if is_new or not gap.get("tg_message_id"):
            await self._send_gap(profile, gap, conv, product)

    async def _send_gap(self, profile: Profile, gap: dict, conv: dict | None, product: dict | None) -> None:
        msg_id = await self.tg.send(tgfmt.gap_message(profile.account, conv, gap["question"], product, gap["id"],
                                                      gap.get("hits") or 1, iso()), profile.tg_chat,
                                    buttons=tgfmt.gap_buttons(gap["id"]), topic=self.topic(profile.account, "savol"))
        if msg_id:
            # Guruh ID'si yuborilgandan KEYIN olinadi: shu yuborishda supergroup'ga ko'chgan bo'lishi mumkin
            self.db.set_gap_tg(gap["id"], self._chat(profile), msg_id)

    # --- Lid xabari (guruhda bitta xabar, holati o'zida yangilanib turadi) ---
    async def send_lead(self, profile: Profile, conv: dict, lead: dict, source: str) -> int | None:
        return await self._deliver_lead(self._add_lead(profile, conv, lead, source))

    def _add_lead(self, profile: Profile, conv: dict, lead: dict, source: str) -> int:
        """Lidni bazaga yozadi. Shundan keyin _deliver_lead chaqirilishi shart: ungacha fon vazifasi bu lidga tegmaydi."""
        lead_id = self.db.add_lead(profile.id, conv["id"], lead.get("phone") or conv.get("phone"), lead, source, tg_sent=False)
        self._sending_leads.add(lead_id)
        return lead_id

    async def _deliver_lead(self, lead_id: int) -> int | None:
        self._sending_leads.add(lead_id)
        try:
            lead = self.db.get_lead(lead_id)
            account, conv = self._lead_owner(lead)
            profile = self.profiles.get(lead["account_id"])
            if not conv.get("name") and conv.get("igsid") and profile:  # kommentdan kelgan mijozning ismi hali so'ralmagan
                info = await profile.ig.get_user(conv["igsid"])
                conv = self.db.ensure_conv(profile.id, conv["igsid"], info.get("username"), info.get("name"))
            await self._fill_product(lead, account, conv)
            text, buttons, _ = self._lead_card(lead, conv)
            chat = account.get("tg_chat_id") or None
            msg_id = await self.tg.send(text, chat, buttons=buttons, topic=self.topic(account, "lid"), preview=self._product_line(lead)[1])
            if msg_id:  # guruh ID'si yuborilgandan KEYIN olinadi: shu yuborishda supergroup'ga ko'chgan bo'lishi mumkin
                self.db.mark_lead_sent(lead_id, self.tg.resolve(chat), msg_id, text)
            return msg_id
        finally:
            self._sending_leads.discard(lead_id)

    def _lead_owner(self, lead: dict) -> tuple[dict, dict]:
        return (self.db.get_account(lead["account_id"]) or {},
                self.db.get_conv(lead["conv_id"]) or {"id": lead["conv_id"], "phone": lead["phone"]})

    async def _update_lead(self, profile: Profile, conv: dict, data: dict, source: str) -> None:
        """Lid yuborilgach raqam, ism yoki mahsulot aniqlashsa guruhdagi xabarning o'zi yangilanadi."""
        last = self.db.last_lead(conv["id"])
        if last and last["cpa_at"] and data.get("phone") and data["phone"] != last["cpa_phone"]:
            # CPA saytga eski raqam kiritib bo'lingan: yangi raqam alohida lid bo'lib, o'z tugmasi bilan keladi
            await self.send_lead(profile, conv, data, source)
            return
        lead = self.db.update_last_lead(conv["id"], conv.get("phone"), data)
        if lead:
            await self._show_lead(lead["id"])

    async def _fill_product(self, lead: dict, account: dict, conv: dict) -> None:
        """Lidning mahsuloti: avval mijoz bosgan reklama yoki post, bo'lmasa suhbat. Topilgani lidga yoziladi va keyin almashmaydi.
        Topilmasa, mijoz yana biror narsa yozgandan keyin qayta qidiriladi."""
        data, seen = lead["data"], self.db.max_message_id(lead["conv_id"])
        if data.get("product_found") or self._product_tried.get(lead["id"]) == seen:
            return
        self._product_tried[lead["id"]] = seen
        product = await self._lead_product(data, account, conv)
        if product:
            data.update(product_id=product["id"], interest=product["name"], product_found=1)
            self.db.set_lead_data(lead["id"], {**self.db.get_lead(lead["id"])["data"], **data})
            self._product_tried.pop(lead["id"], None)

    async def _lead_product(self, data: dict, account: dict, conv: dict) -> dict | None:
        products = self.db.products_of(account) if account else []
        since, profile = iso(now() - POST_CLUE), self.profiles.get(account.get("id"))
        clues = self.db.seen_posts(conv, since)
        ad = json.loads(conv.get("ad") or "{}")
        if ad.get("at", "") >= since:
            clues = sorted([ad, *clues], key=lambda c: c["at"], reverse=True)
        for clue in clues:
            linked = self.db.products_for_post(clue["post_id"]) if clue.get("post_id") else []
            if linked:
                return next((p for p in linked if p["id"] == data.get("product_id")), linked[0])
            caption = clue.get("title")
            if not caption and clue.get("post_id") and profile:
                caption = (await profile.ig.get_media(clue["post_id"])).get("caption")
            # Mahsulot nomi post matnining boshida turadi; oxirida boshqa mahsulotlar ham sanalishi mumkin
            if found := leadcard.find_product((caption or "")[:150], products):
                return found
        if product := self.db.get_product(data.get("product_id")) or leadcard.find_product(data.get("interest"), products):
            return product
        texts = [m["text"] for m in self.db.history(conv["id"]) if m["role"] == "user" and m["created_at"] >= since]
        return next((p for t in reversed(texts) if (p := leadcard.find_product(t, products))), None)

    def _lead_card(self, lead: dict, conv: dict) -> tuple[str, tgfmt.Buttons | None, leadcard.Talk]:
        """Lid xabarining hozirgi matni, tugmasi va suhbat holati."""
        history = self.db.history(lead["conv_id"])
        talk = leadcard.talk_state(history, self.db.has_open_question(lead["conv_id"]))
        product, url = self._product_line(lead)
        note, unsure = self.cpa_note(lead)
        text = tgfmt.lead_message(lead["conv_id"], lead["phone"], self._lead_name(lead, conv, history), product, url, talk.status,
                                  duplicate=self.db.cpa_duplicate(lead), note=note)
        item = self.db.get_product(lead["data"].get("product_id"), lead["account_id"])
        site = site_of(item) if stream_url(item) else None
        return text, None if lead["cpa_at"] else tgfmt.lead_buttons(lead["id"], lead["conv_id"], site.name if site else None, unsure), talk

    def cpa_note(self, lead: dict) -> tuple[str, bool]:
        """(lid xabaridagi yuborish natijasi, oldingi yuborishga javob kelmaganmi)."""
        orders = self.db.market_orders(lead["id"])
        if lead["cpa_at"]:
            done = [f"{order_site(o).name.upper()}'GA YUBORILDI." + (f" Buyurtma raqami: {o['market_id']}" if o["market_id"] else "")
                    for o in orders if o["status"] == "yuborildi"]
            return "\n".join(done) or tgfmt.CPA_BY_HAND, False
        last = orders[-1] if orders else {}
        if last.get("status") == "noaniq":
            name = order_site(last).name
            return f"DIQQAT: {name} javob bermadi, lid yetgan-yetmagani noma'lum. Avval {name} panelida tekshiring, u yerda bo'lmasa qayta yuboring", True
        return (f"YUBORILMADI: {last['message']}" if last.get("status") == "xato" else ""), False

    def _product_line(self, lead: dict) -> tuple[str | None, str | None]:
        """Lid mahsulotining nomi va havolasi: oqimi bo'lsa — shu profilning oqim havolasi, bo'lmasa — mahsulot sahifasi."""
        data = lead["data"]
        product = self.db.get_product(data.get("product_id"), lead.get("account_id"))
        if product:
            return product["name"], stream_url(product) or product.get("source_url")
        interest = str(data.get("interest") or "").strip()
        return (None if interest.lower().startswith("aniqlan") else interest or None), None  # AI ba'zan «Aniqlanmagan…» deb yozadi

    @staticmethod
    def _lead_name(lead: dict, conv: dict, history: list[dict]) -> str | None:
        return lead["data"].get("name") or leadcard.said_name([m["text"] for m in history if m["role"] == "user"]) or conv.get("name")

    def lead_name(self, lead: dict, conv: dict) -> str | None:
        return self._lead_name(lead, conv, self.db.history(lead["conv_id"]))

    def _sample_card(self, lead: dict, name: str, account_id: int) -> str:
        """Paneldagi sinov suhbati uchun: guruhga qanday xabar ketishini ko'rsatadi."""
        product, url = self._product_line({"data": lead, "account_id": account_id})
        return tgfmt.lead_message(None, lead.get("phone"), lead.get("name") or name, product, url, leadcard.CHATBOT)

    async def _show_lead(self, lead_id: int, remind: bool = False) -> bool:
        """Guruhdagi lid xabarini bazadagi hozirgi holatga keltiradi. False — Telegram qabul qilmadi, keyinroq urinish kerak.
        Qulf ichida bazadan qayta o'qiladi: holat yangilanayotganda CPA tugmasi bosilsa ham eski matn ustidan yozilmaydi."""
        async with self._card_locks.setdefault(lead_id, asyncio.Lock()):
            lead = self.db.get_lead(lead_id)
            if not lead or not lead["tg_message_id"]:
                return True
            account, conv = self._lead_owner(lead)
            await self._fill_product(lead, account, conv)
            text, buttons, talk = self._lead_card(lead, conv)
            chat = self.tg.resolve(lead["tg_chat_id"])
            if text != lead["card"]:
                if not await self.tg.edit(chat, lead["tg_message_id"], text, buttons=buttons, preview=self._product_line(lead)[1]):
                    return False
                self.db.set_lead_card(lead_id, text)
            if remind and self._needs_reminder(lead, talk):
                name = self._lead_name(lead, conv, self.db.history(lead["conv_id"]))
                if not await self.tg.send(tgfmt.lead_reminder(lead["conv_id"], name, talk.asked["text"]), chat,
                                          reply_to=lead["tg_message_id"], topic=self.topic(account, "lid")):
                    return False
                self.db.set_lead_reminded(lead_id, talk.asked["id"])
            return True

    def _needs_reminder(self, lead: dict, talk: leadcard.Talk) -> bool:
        """Lid kelgandan keyin mijoz yana yozib, javobsiz qoldi. Har javobsiz qolishda bitta eslatma: keyingisi faqat javobdan so'ng."""
        if not talk.overdue or lead["first_msg"] is None or talk.asked["id"] <= lead["first_msg"]:
            return False
        if lead["reminded_msg"] and (not talk.answered or talk.answered["id"] < lead["reminded_msg"]):
            return False
        return self.db.last_lead(lead["conv_id"])["id"] == lead["id"]

    async def refresh_lead_cards(self) -> None:
        """Fon vazifasi: lid xabarlaridagi holatni yangilaydi va javobsiz qolgan mijozni eslatadi."""
        down = set()
        for lead_id in self.db.live_leads(iso(now() - CARD_LIVE)):
            chat = self.db.get_lead(lead_id)["tg_chat_id"]
            if chat not in down and not await self._show_lead(lead_id, remind=True):
                down.add(chat)  # bu guruh hozir qabul qilmayapti — qolganini keyingi safar

    async def _show_pressed(self, lead: dict, chat_id: str, message_id: int | None) -> None:
        if not lead["tg_message_id"] and message_id:  # juda eski lid: xabari bazada saqlanmagan
            self.db.mark_lead_sent(lead["id"], chat_id, message_id)
        await self._show_lead(lead["id"])

    async def _cpa_callback(self, lead_id: int, who: str, chat_id: str, message_id: int | None) -> str:
        """«CPA saytga yubordim». Ekranda qisqa ko'rinadigan javobni qaytaradi."""
        lead = self.db.get_lead(lead_id)
        if not lead:
            return "Lid topilmadi"
        if self.db.mark_cpa(lead_id, who):
            toast = "Belgilandi: CPA saytga yuborildi"
            self.db.log("lid", f"CPA saytga yuborildi: {lead['phone']} ({who})", lead["account_id"])
        else:
            toast = f"Avval belgilangan: {self.db.get_lead(lead_id)['cpa_by']}"
        await self._show_pressed(lead, chat_id, message_id)
        await self._warn_same_phone(lead["phone"])
        return toast

    async def _warn_same_phone(self, phone: str) -> None:
        for other in self.db.open_leads_with_phone(phone):  # shu raqamli boshqa ochiq lidlarda ogohlantirish chiqsin
            await self._show_lead(other)

    async def send_to_cpa(self, lead_id: int, who: str, product_id: int | None = None, name: str = "", phone: str = "", force: bool = False) -> Sent:
        """Lidni CPA saytdagi oqimga yuboradi (faqat admin tugmani bossa). product_id, name, phone — admin panelda tekshirib tuzatgani."""
        lead = self.db.get_lead(lead_id)
        if not lead or self.market is None:
            return Sent("yopiq", "Lid topilmadi")
        _, conv = self._lead_owner(lead)
        product = self.db.get_product(product_id or lead["data"].get("product_id"), lead["account_id"])
        known, phone = self.lead_name(lead, conv), phone or lead["phone"]
        if not lead["cpa_at"]:  # yuborilgan lid o'zgarmaydi: bu shu mijozga yana bir mahsulot
            data = {**lead["data"], **({"name": name} if name and name != known else {})}
            if product_id and product:
                data.update(product_id=product["id"], interest=product["name"], product_found=1)
            self.db.correct_lead(lead, phone, data)
            lead = self.db.get_lead(lead_id)
        name = name or known or conv.get("username") or "Mijoz"  # sayt ismsiz buyurtmani qabul qilmaydi
        result = await self.market.send(lead, product, name, phone, who, force=force)
        if result.status == "yuborildi":
            self.db.mark_cpa(lead_id, who)
            self.db.log("lid", f"{site_of(product).name}'ga yuborildi: {phone}, {product['name']} ({who})", lead["account_id"])
        await self._show_lead(lead_id)
        await self._warn_same_phone(phone)
        return result

    async def _send_callback(self, lead_id: int, who: str, force: bool, chat_id: str, message_id: int | None) -> tuple[str, bool]:
        """«Shoxmarket'ga yuborish»: (ekrandagi javob, o'qib olinadigan oynadami)."""
        lead = self.db.get_lead(lead_id)
        if not lead:
            return "Lid topilmadi", True
        if lead["cpa_at"]:
            await self._show_pressed(lead, chat_id, message_id)
            return f"Avval yuborilgan: {lead['cpa_by']}", False
        result = await self.send_to_cpa(lead_id, who, force=force)
        if result.status == "yuborildi":
            return "CPA saytga yuborildi" + (f". Buyurtma raqami: {result.market_id}" if result.market_id else ""), False
        return f"Yuborilmadi: {result.message}", True

    def cpa_choices(self, account: dict, lead: dict) -> list[dict]:
        """Paneldagi yuborish oynasi uchun: profilning oqimi bor mahsulotlari (lidning o'z mahsuloti ham), nom tartibida."""
        rows = {p["id"]: p for p in self.db.products_of(account)}
        if own := self.db.get_product(lead["data"].get("product_id"), lead["account_id"]):
            rows[own["id"]] = own
        return sorted(({**p, "site": site_of(p), "link": stream_url(p)} for p in rows.values() if problem(p) is None), key=lambda p: p["name"].lower())

    async def send_due_reminders(self) -> int:
        """«Keyinroq» bosilgan savollarni vaqti kelganda qayta yuboradi."""
        n = 0
        for gap in self.db.due_reminders():
            profile = self.profiles.get(gap["account_id"])
            if profile:
                await self._send_gap(profile, gap, None, self.db.get_product(gap.get("product_id")))
                n += 1
        return n

    @staticmethod
    def _answer_note(question: str, answer: str) -> str:
        return (f"Do'kon egasi mijozning savoliga javob bergan.\nSavol: {question}\nJavob: {answer}\n"
                "Shu javobni mijozga tabiiy, qisqa qilib yetkaz (qayta salomlashma), so'ng suhbatni davom ettir. "
                "Bu savolni `unknown_question` ga qayta yozma.")

    async def _deliver_answer(self, conv_id: str, question: str, answer: str) -> bool:
        """Egasining javobini mijozga yetkazadi. AI panelda o'chirilgan bo'lsa — javob so'zma-so'z yuboriladi."""
        conv = self.db.get_conv(conv_id)
        profile = self.profiles.get(conv["account_id"]) if conv else None
        if not conv or not profile or not self.dm_window_open(conv_id):
            return False  # Instagram 24 soatdan keyin (yoki faqat komment yozgan bo'lsa) yozishga ruxsat bermaydi
        async with self._locks.setdefault(conv_id, asyncio.Lock()):
            if conv.get("ai_enabled") and self.ai is not None:
                if await self.reply(conv_id, extra_note=self._answer_note(question, answer), source="xotira", force=True):
                    return True
            # AI o'chirilgan yoki hozir ishlamayapti — javob egasi yozganidek ketadi
            try:
                mids = await self.send_dm(profile, conv["igsid"], answer)
            except IGError as e:
                await self._ig_failed(profile, e, "egasining javobi")
                return False
            self.db.add_message(conv_id, "operator", answer, "xotira", mids[0] if mids else None)
            return True

    async def answer_gap(self, gap_id: int, answer: str, source: str = "panel", scope: str = "profil") -> int:
        """Egasining javobini xotiraga saqlaydi va kutayotgan mijozlarga yuboradi. Yuborilganlar sonini qaytaradi."""
        gap = self.db.get_gap(gap_id)
        answer = answer.strip()
        if not gap or not answer:
            return 0
        account_id = None if scope == "hammasi" else gap["account_id"]
        self.db.add_memory(gap["question"], answer, account_id, gap.get("product_id"), source)
        self.db.set_gap(gap_id, answer, "javob_berildi")
        self.db.log("xotira", f"Saqlandi: {gap['question']} → {answer[:100]}", gap["account_id"])

        sent = 0
        profile = self.profiles.get(gap["account_id"])
        if profile is None or not profile.cfg.get("xotira.mijozga_darhol_yuborish", True):
            return 0
        for conv_id in self.db.gap_waiters(gap_id):
            if (gap_id, conv_id) in self._delivered:
                continue
            self._delivered.add((gap_id, conv_id))
            if await self._deliver_answer(conv_id, gap["question"], answer):
                sent += 1
        return sent

    async def handle_telegram_update(self, update: dict, admin_ids: set[str]) -> None:
        """Telegram: Reply bilan javob, tugmalar (callback), /start bilan guruhni ulash, /holat, /savollar."""
        if update.get("callback_query"):
            await self._handle_callback(update["callback_query"], admin_ids)
            return
        if update.get("my_chat_member"):
            await self._bot_rights_changed(update["my_chat_member"])
            return
        msg = update.get("message") or {}
        if msg.get("migrate_to_chat_id"):
            self.tg.migrate(str(msg["chat"]["id"]), str(msg["migrate_to_chat_id"]))
            return
        text = (msg.get("text") or "").strip()
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        user_id = str((msg.get("from") or {}).get("id", ""))
        if not text or not chat_id:
            return
        if text.startswith("/"):
            await self._handle_command(text, chat_id, user_id, admin_ids, msg)
            return
        reply_to = msg.get("reply_to_message") or {}
        thread = msg.get("message_thread_id") if msg.get("is_topic_message") else None
        if not reply_to or (admin_ids and user_id not in admin_ids):
            return
        gap = self.db.gap_by_tg(chat_id, reply_to.get("message_id"))
        if not gap:
            return
        if gap["status"] == "javob_berildi":
            await self.tg.send("Bu savolga allaqachon javob berilgan. O'zgartirish uchun panel → Xotira.", chat_id, msg.get("message_id"), thread=thread)
            return
        if gap["status"] != "kutilmoqda":
            self.db.set_gap(gap["id"], None, "kutilmoqda")
        sent = await self.answer_gap(gap["id"], text, source="telegram")
        prof = self.profiles.get(gap["account_id"])
        account = prof.account if prof else {}
        await self.tg.send(tgfmt.gap_saved_message(account, gap["question"], text, sent), chat_id, msg.get("message_id"), thread=thread)
        await self.tg.edit(chat_id, reply_to["message_id"],
                           tgfmt.stamp(tgfmt.gap_message(account, None, gap["question"], self.db.get_product(gap.get("product_id")), gap["id"]),
                                       "✅ Javob berildi"))

    async def _bot_rights_changed(self, change: dict) -> None:
        """Bot guruhda admin qilindi — topiclarni darhol ochamiz."""
        chat_id = str((change.get("chat") or {}).get("id", ""))
        member = change.get("new_chat_member") or {}
        if member.get("status") == "administrator" and member.get("can_manage_topics") and self._known_chat(chat_id):
            await self.tg.setup_topics(chat_id)

    async def _handle_command(self, text: str, chat_id: str, user_id: str, admin_ids: set[str], msg: dict) -> None:
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        thread = msg.get("message_thread_id") if msg.get("is_topic_message") else None  # qaysi topicda so'ralsa, o'sha yerda javob
        if cmd == "/start" and arg.startswith("bind_"):
            target = self.db.kv_get(f"tg_bind:{arg}")
            if not target:
                await self.tg.send("Ulash havolasi eskirgan — paneldan yangisini oling.", chat_id)
                return
            self.db.kv_set(f"tg_bind:{arg}", "")  # bir martalik: guruhdagilar kodni ko'radi, boshqa guruhda ishlata olmasin
            title = (msg.get("chat") or {}).get("title") or chat_id
            if target == "main":
                self.db.kv_set("cfg:telegram_chat_id", chat_id)
                self.tg.default_chat_id = chat_id
                if self.on_main_chat:
                    self.on_main_chat(chat_id)
                where = "Asosiy guruh"
            else:
                self.db.update_account(int(target), tg_chat_id=chat_id, tg_topic="")  # yangi guruhda standart topiclar ochiladi
                self.reload()
                acc = self.db.get_account(int(target)) or {}
                where = f"«{acc.get('name')}» profili"
            self.db.log("telegram", f"{title} guruhi ulandi → {where}")
            problem = await self.tg.setup_topics(chat_id)
            topics = f"⚠️ Xabarlar hozircha bitta oqimga keladi. {tgfmt.esc(problem)}" if problem else "Har xabar o'z topigiga tushadi."
            await self.tg.send(f"✅ <b>Telegram-guruh ulandi</b>\n{tgfmt.esc(where)} lidlari, savollari va ogohlantirishlari shu yerga keladi.\n{topics}\n\n"
                               "Buyruqlar: /holat — bugungi natijalar, /savollar — javob kutayotgan savollar", chat_id)
            return
        if admin_ids:
            if user_id not in admin_ids:
                return
        elif not self._known_chat(chat_id):
            return  # botga begona odam yozdi — sotuv natijalarini ko'rsatmaymiz
        if cmd == "/holat":
            st = self.db.lead_stats(1)
            pending = len(self.db.list_gaps(status="kutilmoqda"))
            await self.tg.send(f"📊 <b>Oxirgi 24 soat</b>\n🟢 Lidlar: {st['jami']}\n💰 Sotildi: {st['sotildi']}\n"
                               f"🚫 Bo'lmadi: {st['bolmadi']}\n❓ Javob kutayotgan savollar: {pending}", chat_id, thread=thread)
        elif cmd == "/savollar":
            gaps = self.db.list_gaps(status="kutilmoqda")[:10]
            if not gaps:
                await self.tg.send("🎉 Javob kutayotgan savol yo'q", chat_id, thread=thread)
            for gap in gaps:
                profile = self.profiles.get(gap["account_id"])
                if profile:
                    await self._send_gap(profile, gap, None, self.db.get_product(gap.get("product_id")))

    def _known_chat(self, chat_id: str) -> bool:
        return chat_id in {self.tg.resolve(a.get("tg_chat_id")) for a in self.db.list_accounts()} | {self.tg.resolve()}

    async def _handle_callback(self, cq: dict, admin_ids: set[str]) -> None:
        data = cq.get("data") or ""
        user = cq.get("from") or {}
        who = user.get("first_name") or user.get("username") or "admin"
        msg = cq.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        message_id = msg.get("message_id")
        if admin_ids and str(user.get("id")) not in admin_ids:
            await self.tg.answer_callback(cq["id"], "Sizda ruxsat yo'q")
            return
        parts = data.split(":")
        kind = parts[0]
        note, toast, alert = "", "", False
        log.info("Telegram tugma: %s (%s)", data, who)
        try:
            if kind == "demo":
                note, toast = f"✓ Tugma ishlayapti — {who} (bu namuna xabar)", "Namuna: tugma ishlayapti ✓"
            elif kind == "cpa" and len(parts) == 2:
                toast = await self._cpa_callback(int(parts[1]), who, chat_id, message_id)
            elif kind == "yubor" and len(parts) in (2, 3):
                toast, alert = await self._send_callback(int(parts[1]), who, len(parts) == 3, chat_id, message_id)
            elif kind == "lead" and len(parts) == 3:  # eski ko'rinishdagi xabarlarda qolgan tugmalar
                lead = self.db.get_lead(int(parts[2]))
                if lead:
                    status = "sotildi" if parts[1] == "sold" else "bolmadi"
                    self.db.set_lead_status(lead["id"], status, who)
                    toast = "Belgilandi ✓"
                    conv = self.db.get_conv(lead["conv_id"]) or {}
                    await self._show_pressed(lead, chat_id, message_id)
                    self.db.log("lid", f"{conv.get('username') or lead['phone']}: {status} ({who})", lead["account_id"])
            elif kind == "gap" and len(parts) == 3:
                gap = self.db.get_gap(int(parts[2]))
                if gap:
                    profile = self.profiles.get(gap["account_id"])
                    account = profile.account if profile else {}
                    base = tgfmt.gap_message(account, None, gap["question"], self.db.get_product(gap.get("product_id")), gap["id"])
                    if parts[1] == "no":
                        self.db.set_gap(gap["id"], None, "e'tiborsiz")
                        await self.tg.edit(chat_id, message_id, tgfmt.stamp(base, f"❌ Kerak emas — {who}"))
                        toast = "E'tiborsiz qoldirildi"
                    else:
                        self.db.snooze_gap(gap["id"], 3)
                        await self.tg.edit(chat_id, message_id, tgfmt.stamp(base, f"⏰ 3 soatdan keyin yana eslatiladi — {who}"))
                        toast = "3 soatdan keyin eslataman"
            elif kind == "ho" and len(parts) >= 3:
                conv_id = ":".join(parts[2:])
                if parts[1] == "ai":
                    self.db.update_conv(conv_id, ai_enabled=1, paused_until=None, handoff_sent=0)
                    note, toast = f"🤖 AI yana javob beryapti — {who}", "AI yoqildi"
                else:
                    note, toast = f"✅ {who} mijoz bilan gaplashdi", "Belgilandi"
            elif kind == "mod" and len(parts) >= 4:
                profile = self.profiles.get(int(parts[2]))
                comment_id = ":".join(parts[3:])
                if profile:
                    if parts[1] == "show":
                        await profile.ig.unhide_comment(comment_id)
                        note, toast = f"↩️ Izoh qayta ochildi — {who}", "Izoh ochildi"
                    else:
                        await profile.ig.delete_comment(comment_id)
                        note, toast = f"🗑 Izoh o'chirildi — {who}", "O'chirildi"
                    row = self.db.get_comment(comment_id)
                    if row:
                        self.db.add_comment(**{**row, "action": f"{row.get('action')}, {note}"})
        except IGError as e:
            toast = f"Instagram xatosi: {str(e)[:120]}"
        if note and message_id:
            plain = tgfmt.esc(msg.get("text") or "")
            await self.tg.edit(chat_id, message_id, f"{plain}\n\n<b>{tgfmt.esc(note)}</b>")
        await self.tg.answer_callback(cq["id"], toast, alert=alert)

    # --- Kommentlar ---
    async def handle_comment(self, profile: Profile, value: dict) -> None:
        comment_id = value.get("id")
        text = (value.get("text") or "").strip()
        if not comment_id or not text or self.db.comment_seen(comment_id) or comment_id in self._inflight_comments:
            return
        self._inflight_comments.add(comment_id)
        try:
            await self._process_comment(profile, value, comment_id, text)
        finally:
            self._inflight_comments.discard(comment_id)

    async def _process_comment(self, profile: Profile, value: dict, comment_id: str, text: str) -> None:
        sender = value.get("from") or {}
        user_id, username = sender.get("id"), sender.get("username")
        media_id = (value.get("media") or {}).get("id")
        if user_id == profile.ig_id or (username and username.lower() == profile.username.lower()):
            return
        base_row = dict(id=comment_id, account_id=profile.id, media_id=media_id, user_id=user_id, username=username, text=text)
        if not profile.cfg.get("komment.yoqilgan", True) or not self._allowed(profile, username):
            seen = self.db.get_comment(comment_id) or {}
            self.db.add_comment(**base_row, category="-", action="o'tkazildi", created_at=seen.get("created_at") or iso())
            return

        # Avval yozib qo'yamiz: AI ishlamasa yoki server o'chib qolsa, retry_comments keyin qayta ishlaydi
        prev = self.db.get_comment(comment_id) or {}
        tries = prev.get("tries") or 0
        base_row["created_at"] = prev.get("created_at") or iso()
        self.db.add_comment(**base_row, category="?", action="navbatda", tries=tries + 1)

        media = await profile.ig.get_media(media_id) if media_id else {}
        linked = self.db.products_for_post(media_id) if media_id else []
        block = (
            f"Post matni: {(media.get('caption') or '(nomaʼlum)')[:1500]}\n"
            + (f"Bu postga bog'langan mahsulot(lar): {', '.join(f'[#{p['id']}] «{p['name']}»' for p in linked)}\n" if linked else "")
            + f"\nKomment muallifi: @{username}\nKomment: {text}"
            + ("\n(Bu boshqa kommentga javob)" if value.get("parent_id") else "")
        )
        result: CommentResult | None = None
        if self.ai is not None:
            if trivial_comment(text):
                # Faqat emoji yoki @belgilash — AI'siz: so'rov yubormaymiz
                only_tags = bool(re.fullmatch(r"(\s*@[\w.]+)+\s*", text))
                result = CommentResult(category="BOSHQA" if only_tags else "NEYTRAL", public_reply="" if only_tags else "🤍",
                                       dm_message="", unknown_question=None, product_id=None, reason="faqat emoji/belgilash")
            else:
                result = await self.ai.classify_comment(self.knowledge(profile, with_posts=False),
                                                        comment_rules(profile.cfg, profile.username), block)
                self._note_ai(result)
        if result is None:
            outage = self.ai is None or self.ai.unavailable  # xizmat xatosi urinish hisoblanmaydi
            self.db.add_comment(**base_row, category="?", action="AI javob bermadi", tries=tries if outage else tries + 1)
            if self.ai is not None:
                await self.alert(profile, "ai", f"AI javob bermadi ({self.ai.last_error or 'nomaʼlum xato'}). "
                                                f"@{username} kommenti javob kutmoqda, AI tiklangach o'zi ishlaydi.")
            return
        # Amallardan OLDIN: yarmida uzilsa ham mijozga ikki marta yozilmaydi
        self.db.add_comment(**base_row, category=result.category, action="bajarilmoqda")

        category = result.category
        keywords = [k.lower() for k in profile.cfg.get("komment.direct_kalit_sozlar", []) or []]
        if category in ("NEYTRAL", "BOSHQA") and (any(k in text.lower() for k in keywords) or text.strip() in ("+", "++", "+++")):
            category = "SAVOL"

        actions: list[str] = []
        public = ""
        already = self.db.recent_comment_reply(profile.id, user_id, media_id) if user_id else None
        if already and category in ("SAVOL", "XARID", "NEYTRAL"):
            # Shu mijozga shu post ostida yaqinda javob berganmiz — takrorlamaymiz (Direct'da davom etadi)
            self.db.add_comment(**base_row, category=category, action="takror — javob yozilmadi", public_reply="")
            return
        if category in ("HAQORAT", "SALBIY", "SPAM") and profile.cfg.get("moderatsiya.yoqilgan", True):
            mode = profile.cfg.get(f"moderatsiya.{category.lower()}", "yashirish")
            try:
                if mode == "ochirish":
                    await profile.ig.delete_comment(comment_id)
                    actions.append("o'chirildi")
                elif mode == "yashirish":
                    await profile.ig.hide_comment(comment_id)
                    actions.append("yashirildi")
                else:
                    actions.append("tegilmadi")
            except IGError as e:
                await self._ig_failed(profile, e, "moderatsiya")
                actions.append("xato")
            if profile.cfg.get("moderatsiya.telegramga_yuborish", True):
                await self.tg.send(tgfmt.moderation_message(profile.account, username, text, category, actions[-1],
                                                            media.get("permalink")), profile.tg_chat,
                                   buttons=tgfmt.moderation_buttons(profile.id, comment_id, actions[-1]), topic=self.topic(profile.account, "izoh"))
        else:
            want_dm = category in ("SAVOL", "XARID", "SHIKOYAT") and profile.cfg.get("komment.directga_yozish", True)
            dm_ok = False
            if want_dm and result.dm_message and user_id:
                conv = self.db.ensure_conv(profile.id, user_id, username)
                self.db.add_message(conv["id"], "user", f"[Kommentda yozdi] {text}", "comment")
                try:
                    self._note_sent(user_id, split_text(result.dm_message)[0])
                    with self._sending_to(user_id):
                        mids = await profile.ig.private_reply(comment_id, result.dm_message, on_sent=self.db.remember_sent)
                    self.db.add_message(conv["id"], "assistant", result.dm_message, "comment", mids[0] if mids else None)
                    self.db.update_conv(conv["id"], ai_replies=conv.get("ai_replies", 0) + 1)
                    actions.append("Direct'ga yozildi")
                    dm_ok = True
                except IGError as e:
                    log.warning("Private reply xato: %s", e)
                    actions.append("Direct xato")
                    await self._ig_failed(profile, e, "kommentga Direct")
                if result.product_id or linked:
                    lead = dict(conv.get("lead_data") or {})
                    product = self.db.get_product(result.product_id) or (linked[0] if linked else None)
                    if product:
                        lead.setdefault("interest", product["name"])
                        lead.setdefault("product_id", product["id"])
                        self.db.update_conv(conv["id"], lead_data=lead)
                if category == "SHIKOYAT":
                    await self._handoff(profile, conv, "Kommentda shikoyat", text)
                if result.unknown_question:
                    await self.ask_owner(profile, result.unknown_question,
                                         result.product_id or (linked[0]["id"] if linked else None), self.db.get_conv(conv["id"]))

            # Kommentda raqam — toifasidan qat'i nazar lid (masalan faqat "+998 90 123 45 67" yozilgan)
            phone = extract_phone(text)
            if phone and user_id:
                conv = self.db.ensure_conv(profile.id, user_id, username)
                if not conv.get("lead_sent"):
                    lead = {**(conv.get("lead_data") or {}), "phone": phone, "summary": f"Kommentda raqam qoldirdi: {text[:200]}"}
                    lead.setdefault("temperature", "issiq")
                    lead.setdefault("lead_reason", "kommentda raqam qoldirdi")
                    await self.send_lead(profile, {**conv, "phone": phone}, lead, "comment")
                    self.db.update_conv(conv["id"], phone=phone, lead_sent=1, lead_data=lead)
                    actions.append("lid")

            reply_allowed = profile.cfg.get("komment.ochiq_javob", True)
            if category == "NEYTRAL" and not profile.cfg.get("komment.neytral_kommentga_javob", True):
                reply_allowed = False
            reply_text_public = result.public_reply
            if want_dm and not dm_ok:
                # Direct'ga yozib bo'lmadi — "Direct'ga yozdik" deb yolg'on yozmaymiz, javobni komment ostiga beramiz
                reply_text_public = result.public_fallback if category in ("SAVOL", "XARID") else ""
            if reply_allowed and reply_text_public and category != "BOSHQA":
                public = reply_text_public.strip()
                try:
                    await profile.ig.reply_comment(comment_id, public)
                    actions.append("ochiq javob")
                except IGError as e:
                    log.warning("Kommentga javob xato: %s", e)
                    await self._ig_failed(profile, e, "komment javobi")
                    public = ""

        self.db.add_comment(**base_row, category=category, action=", ".join(actions) or "javobsiz", public_reply=public)

    async def retry_comments(self) -> int:
        """AI ishlamaganda (yoki server o'chib qolganda) qayta ishlanmay qolgan kommentlar."""
        done = 0
        for row in self.db.failed_comments(iso(now() - COMMENT_RETRY), MAX_TRIES):
            if not self._ai_usable():
                break
            profile = self.profiles.get(row["account_id"])
            if not profile or row["id"] in self._inflight_comments:
                continue
            value = {"id": row["id"], "text": row["text"], "from": {"id": row["user_id"], "username": row["username"]},
                     "media": {"id": row["media_id"]}}
            self._inflight_comments.add(row["id"])
            try:
                await self._process_comment(profile, value, row["id"], row["text"])
            except Exception:  # noqa: BLE001
                log.exception("Kommentni qayta ishlashda xato")
            finally:
                self._inflight_comments.discard(row["id"])
            done += (self.db.get_comment(row["id"]) or {}).get("category") != "?"
        return done

    # --- Instagram tarixini o'qish va o'rganish ---
    async def import_history(self, profile: Profile, max_conversations: int = 100, analyze: bool = True) -> dict:
        """Eski Direct yozishmalarni Instagram'dan oladi, bazaga yozadi va (Claude bo'lsa) tahlil qilib takliflar beradi.
        Hech kimga xabar yuborilmaydi."""
        report = {"dialoglar": 0, "xabarlar": 0, "takliflar": 0, "savollar": 0, "maslahatlar": []}
        convs = await profile.ig.conversations(limit=max_conversations)
        transcripts: list[str] = []
        for c in convs:
            others = [p for p in ((c.get("participants") or {}).get("data") or []) if str(p.get("id")) != profile.ig_id]
            if not others:
                continue
            customer = others[0]
            conv = self.db.ensure_conv(profile.id, str(customer["id"]), customer.get("username"))
            msgs = sorted(await profile.ig.conversation_messages(c["id"]), key=lambda m: m.get("created_time", ""))
            lines = []
            for m in msgs:
                text = (m.get("message") or "").strip()
                if not text:
                    continue
                ours = str((m.get("from") or {}).get("id")) == profile.ig_id
                created = (m.get("created_time") or "").replace("+0000", "+00:00") or None
                if m.get("id") and not self.db.has_mid(m["id"]) and not self.db.has_same_message(conv["id"], ours, text, created):
                    self.db.add_message(conv["id"], "operator" if ours else "user", text, "tarix", m["id"], created_at=created)
                    report["xabarlar"] += 1
                masked = PHONE_RE.sub("<TEL>", text)[:500]
                lines.append(("D: " if ours else "M: ") + masked)
            if lines:
                transcripts.append("\n".join(lines))
                report["dialoglar"] += 1
        if analyze and self.ai is not None and transcripts:
            knowledge = self.knowledge(profile)
            chunk, chunks = [], []
            for t in transcripts:
                chunk.append(t)
                if sum(len(x) for x in chunk) > 40000:
                    chunks.append(chunk)
                    chunk = []
            if chunk:
                chunks.append(chunk)
            products = {p["name"].lower(): p["id"] for p in self.products_for(profile)}
            for part in chunks:
                result = await self.ai.analyze_history(knowledge, "\n\n---\n\n".join(part))
                if result is None:
                    continue
                for faq in result.faqs:
                    pid = next((v for k, v in products.items() if faq.product and faq.product.lower() in k), None)
                    if self.db.add_suggestion(profile.id, faq.question, faq.answer, pid):
                        report["takliflar"] += 1
                for q in result.open_questions:
                    _, is_new = self.db.add_gap(profile.id, q)
                    report["savollar"] += int(is_new)
                report["maslahatlar"] += result.tips
        self.db.kv_set(f"tarix:{profile.id}", json.dumps({**report, "vaqt": iso()}, ensure_ascii=False))
        self.db.log("tarix", f"{report['dialoglar']} ta eski dialog o'qildi: {report['takliflar']} ta javob taklifi, "
                             f"{report['savollar']} ta yangi savol", profile.id)
        if report["takliflar"] or report["savollar"]:
            await self.tg.send(f"📚 <b>{tgfmt.esc(profile.account.get('name'))}</b>: eski yozishmalar o'rganildi — "
                               f"{report['takliflar']} ta javob taklifi va {report['savollar']} ta savol panelda tasdiqlashingizni kutmoqda.",
                               profile.tg_chat, topic="tizim")
        return report

    # --- Sinov (panelda): Instagram'ga hech narsa yuborilmaydi, faqat nima bo'lishini ko'rsatadi ---
    async def simulate_dm(self, profile: Profile, chat: list[dict], state: dict) -> dict:
        msgs: list[dict] = []
        for m in chat:
            role = "user" if m["role"] == "user" else "assistant"
            if msgs and msgs[-1]["role"] == role:
                msgs[-1]["content"][0]["text"] += "\n" + m["text"]
            else:
                msgs.append({"role": role, "content": [{"type": "text", "text": m["text"]}]})
        conv = {"id": "sinov", "igsid": "sinov", "username": "sinov_mijoz", "name": "Sinov mijoz",
                "phone": state.get("phone"), "lead_data": state.get("lead", {}), "ai_replies": state.get("n", 0),
                "lead_sent": state.get("lead_sent", 0)}
        msgs.append({"role": "system", "content": self._state_note(conv)})
        result = await self.ai.dm_reply(self.knowledge(profile), dm_rules(profile.cfg, profile.username), msgs)
        if result is None:
            return {"error": getattr(self.ai, "last_error", "") or "nomaʼlum xato"}
        last_user = chat[-1]["text"] if chat else ""
        phone = conv["phone"] or extract_phone(last_user) or extract_phone(result.phone)
        lead = dict(conv["lead_data"])
        for key in ("name", "interest", "for_whom", "region", "product_id"):
            if getattr(result, key):
                lead[key] = getattr(result, key)
        lead["summary"] = result.summary
        reply = (result.reply or "").strip()
        events: list[dict] = []
        if phone and not conv["lead_sent"]:
            confirm = profile.cfg.get("sotuv.raqam_tasdiq_matni", "")
            if is_cyrillic(last_user):
                confirm = profile.cfg.get("sotuv.raqam_tasdiq_matni_kirill", confirm)
            reply = f"{reply}\n\n{confirm}".strip()
            lead["phone"] = phone
            lead["temperature"] = result.temperature
            lead["lead_reason"] = result.lead_reason
            events.append({"title": "🆕 Telegram guruhga lid ketadi",
                           "html": self._sample_card(lead, conv["name"], profile.id)})
            state["lead_sent"] = 1
        if result.unknown_question:
            events.append({"title": "❓ Sizga savol keladi (Reply qilib javob berasiz)",
                           "html": tgfmt.gap_message(profile.account, conv, result.unknown_question,
                                                     self.db.get_product(result.product_id), 0)})
        if result.needs_human:
            events.append({"title": "🙋 Operator chaqiriladi, AI shu dialogda to'xtaydi",
                           "html": tgfmt.handoff_message(profile.account, conv, result.handoff_reason or "", last_user)})
        state.update(phone=phone, lead=lead, n=state.get("n", 0) + 1)
        product = self.db.get_product(result.product_id)
        info = {"mahsulot": product["name"] if product else (result.interest or ""), "telefon": phone or "",
                "viloyat": lead.get("region") or "", "kim_uchun": lead.get("for_whom") or "", "xulosa": result.summary}
        return {"reply": reply, "events": events, "info": info}

    async def simulate_comment(self, profile: Profile, text: str) -> dict:
        block = f"Post matni: (sinov)\n\nKomment muallifi: @sinov_mijoz\nKomment: {text}"
        result = await self.ai.classify_comment(self.knowledge(profile, with_posts=False), comment_rules(profile.cfg, profile.username), block)
        if result is None:
            return {"error": getattr(self.ai, "last_error", "") or "nomaʼlum xato"}
        category = result.category
        keywords = [k.lower() for k in profile.cfg.get("komment.direct_kalit_sozlar", []) or []]
        if category in ("NEYTRAL", "BOSHQA") and any(k in text.lower() for k in keywords):
            category = "SAVOL"
        action = {
            "HAQORAT": f"Komment {'o‘chiriladi' if profile.cfg.get('moderatsiya.haqorat') == 'ochirish' else 'yashiriladi'}",
            "SALBIY": f"Komment {'o‘chiriladi' if profile.cfg.get('moderatsiya.salbiy') == 'ochirish' else 'yashiriladi'}",
            "SPAM": f"Komment {'o‘chiriladi' if profile.cfg.get('moderatsiya.spam') == 'ochirish' else 'yashiriladi'}",
            "SAVOL": "Direct'ga javob yoziladi + komment ostida qisqa javob",
            "XARID": "Direct'ga javob yoziladi + komment ostida qisqa javob",
            "SHIKOYAT": "Uzr so'raladi, Direct'ga yoziladi, Telegram'ga «Operator kerak»",
            "NEYTRAL": "Qisqa rahmat yoziladi",
            "BOSHQA": "Javob yozilmaydi",
        }[category]
        return {"category": category, "action": action, "public": result.public_reply, "dm": result.dm_message,
                "reason": result.reason}

    # --- Instagram tokenlarini yangilash (60 kunlik token — har 7 kunda yangilaymiz) ---
    async def refresh_tokens(self, every: timedelta = timedelta(days=7)) -> int:
        done = 0
        for profile in list(self.profiles.values()):
            if not profile.account.get("ig_token"):
                continue
            key = f"token_refreshed:{profile.id}"
            last = parse_iso(self.db.kv_get(key))
            if last and now() - last < every:
                continue
            try:
                data = await profile.ig.refresh_token()
            except Exception as e:  # noqa: BLE001
                await self._ig_failed(profile, e, "token yangilash")
                continue
            if data.get("access_token"):
                self.db.update_account(profile.id, ig_token=data["access_token"])
                profile.account["ig_token"] = data["access_token"]
            self.db.kv_set(key, iso())
            done += 1
        return done

    async def retry_unsent_leads(self) -> int:
        """Telegram'ga yetib bormagan lidlarni qayta yuboradi (profil o'chirilgan bo'lsa ham — raqam yo'qolmasin)."""
        sent, down = 0, set()
        for lead in self.db.unsent_leads():
            account = self.db.get_account(lead["account_id"]) or {}
            chat = self.tg.resolve(account.get("tg_chat_id"))
            if chat in down or not self.tg.ready(chat) or lead["id"] in self._sending_leads:
                continue
            if not await self._deliver_lead(lead["id"]):
                down.add(chat)  # bu guruh hozir qabul qilmayapti — qolganini keyingi safar
                continue
            sent += 1
            if sent >= 20:
                break  # Telegram guruhga daqiqasiga ~20 ta xabarga ruxsat beradi
        return sent

    # --- Eslatmalar ---
    async def run_followups(self) -> int:
        since = iso(now() - timedelta(days=1))
        sent = 0
        for conv in self.db.followup_candidates(iso(now() - DM_WINDOW)):
            if not self._ai_usable():
                break
            profile = self.profiles.get(conv["account_id"])
            if not profile or not profile.cfg.get("eslatma.yoqilgan", True):
                continue
            if self.db.count_events("eslatma", since, profile.id) >= int(profile.cfg.get("eslatma.kunlik_limit", 20)):
                continue
            if conv.get("followups_sent", 0) >= int(profile.cfg.get("eslatma.dialog_uchun_max", 1)):
                continue
            if not self.ai_active(conv) or not self._allowed(profile, conv.get("username")):
                continue
            if self.db.last_message_role(conv["id"]) != "assistant":
                continue  # oxirgi xabar operatorniki yoki mijozniki — eslatma kerak emas
            last_bot = parse_iso(conv["last_bot_at"])
            delay = timedelta(minutes=float(profile.cfg.get("eslatma.kechikish_daqiqa", 180)))
            if not last_bot or now() - last_bot < delay or not self.dm_window_open(conv["id"]):
                continue
            async with self._locks.setdefault(conv["id"], asyncio.Lock()):
                if self.db.last_message_role(conv["id"]) != "assistant" or conv["id"] in self._running:
                    continue  # shu paytda mijoz yozdi
                result = await self.reply(conv["id"], extra_note=followup_rules(), source="followup")
            if result is None and not self._ai_usable():
                break  # AI ishlamayapti — yagona eslatma bekorga sarflanmasin
            self.db.update_conv(conv["id"], followups_sent=conv.get("followups_sent", 0) + 1)
            if result:
                sent += 1
                self.db.log("eslatma", conv.get("username") or conv["igsid"], profile.id)
        return sent
