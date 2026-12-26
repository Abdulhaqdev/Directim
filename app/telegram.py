"""Telegram: lidlar, savollar, ogohlantirishlar — tugmalar bilan (Shoxmarket'ga yuborish, CPA saytga yubordim, Kerak emas/Keyinroq, Qayta ochish)."""
from __future__ import annotations

import html
import time
import json
import asyncio
import logging
import re
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

log = logging.getLogger("telegram")

PANEL_URL = ""  # main.py PUBLIC_URL'ni shu yerga yozadi — xabarlarda "panelda ochish" havolalari uchun


def esc(value) -> str:
    return html.escape(str(value)) if value not in (None, "") else "—"


Buttons = list[list[tuple[str, str]]]  # [[(matn, "callback:data" yoki "https://url")]]


def _markup(buttons: Buttons | None) -> dict | None:
    if not buttons:
        return None
    rows = []
    for row in buttons:
        cells = []
        for text, data in row:
            cells.append({"text": text, "url": data} if data.startswith(("http://", "https://")) else
                         {"text": text, "callback_data": data[:64]})
        rows.append(cells)
    return {"inline_keyboard": rows}


def _preview(url: str | None) -> dict:
    return {"url": url, "prefer_small_media": True} if url else {"is_disabled": True}


# Standart topiclar (alohida guruh yoki «turi bo'yicha» tanlangan profil): nomi, belgisi rangi (Telegram faqat 6 ta rangga ruxsat beradi), nima kelishi
TOPICS: dict[str, tuple[str, int, str]] = {
    "lid": ("🟢 Lidlar", 0x8EEE98, "Raqam qoldirgan mijozlar. CPA saytga yuborish tugmasi bilan."),
    "operator": ("🙋 Operator kerak", 0xFB6F5F, "Mijoz odam bilan gaplashmoqchi. «AI davom etsin» tugmasi bilan."),
    "savol": ("❓ Javobsiz savollar", 0xFFD67E, "AI javobini bilmagan savollar. Reply qilib javob yozasiz."),
    "izoh": ("🛡 Salbiy izohlar", 0xCB86DB, "Haqorat va spam izohlar. «Qayta ochish» tugmasi bilan."),
    "tizim": ("⚠️ Tizim", 0x6FB9F0, "Xatolar va hisobotlar, masalan Instagram tokeni ishlamay qolsa."),
}
# Profil o'z topigiga biriktirilganda u yerga faqat lidlar tushadi, qolgan turlar guruhning umumiy topiclariga
SHARED = {"savol": "savol", "operator": "savol", "izoh": "tizim", "tizim": "tizim"}
TOPIC_COLORS = (0x6FB9F0, 0x8EEE98, 0xFFD67E, 0xCB86DB, 0xFF93B2, 0xFB6F5F)
TOPIC_RETRY = 600  # soniya: topiclarni ochib bo'lmasa, shuncha vaqtdan keyin yana urinamiz


class Telegram:
    def __init__(self, bot_token: str, default_chat_id: str):
        self.bot_token = bot_token
        self.default_chat_id = default_chat_id
        self.http = httpx.AsyncClient(timeout=20)
        self.migrations: dict[str, str] = {}   # guruh supergroup'ga aylanganda: eski ID → yangi ID
        self.on_migrate = None                 # main.py saqlab qo'yishi uchun
        self.store = None                      # DB: ochilgan topiclar shu yerda saqlanadi (main.py beradi)
        self.plan = lambda chat: TOPICS        # guruhda qaysi topiclar kerak: kalit → (nomi, rangi). Agent profillarga qarab beradi
        self._topic_lock = asyncio.Lock()
        self._topic_tried: dict[str, float] = {}
        self.topic_problems: dict[str, str] = {}   # guruh → oxirgi urinishdagi muammo (panelda ko'rinadi)
        self._warned = False                   # "sozlanmagan" ogohlantirishi jurnalga bir marta yoziladi

    @property
    def base(self) -> str:
        return f"https://api.telegram.org/bot{self.bot_token}"

    def resolve(self, chat_id: str | None = None) -> str:
        """Xabar haqiqatda boradigan guruh: berilgan yoki asosiy guruh, ko'chgan bo'lsa — yangi ID'si."""
        chat = str(chat_id or self.default_chat_id or "")
        return self.migrations.get(chat, chat)

    def ready(self, chat_id: str | None = None) -> bool:
        return bool(self.bot_token and self.resolve(chat_id))

    async def _call(self, method: str, body: dict, timeout: float | None = None) -> dict:
        try:
            r = await self.http.post(f"{self.base}/{method}", json=body, timeout=timeout or 20)
            return r.json()
        except (httpx.HTTPError, ValueError) as e:
            log.error("Telegram %s ulanish xatosi: %s", method, e)
            return {"ok": False, "description": str(e)}

    # --- Topiclar (forum guruh) ---
    def topics(self, chat_id: str | None = None) -> dict[str, int]:
        """Guruhda ochilgan topiclar: tur → message_thread_id."""
        if not self.store:
            return {}
        return json.loads(self.store.kv_get(f"tg_topics:{self.resolve(chat_id)}") or "{}")

    def _save_topics(self, chat: str, topics: dict[str, int]) -> None:
        self.store.kv_set(f"tg_topics:{chat}", json.dumps(topics))

    def use_topic(self, key: str, link: str) -> bool:
        """Egasi Telegram'da o'zi ochgan topicni biriktiradi (topic havolasi: https://t.me/c/<guruh>/<topic>). False — havola bu guruhniki emas."""
        chat = self.resolve()
        found = re.fullmatch(r"(?:https?://)?t\.me/c/(\d+)/(\d+)(?:/\d+)?/?(?:\?\S*)?", link.strip())
        if not self.store or not found or f"-100{found[1]}" != chat:
            return False
        self._save_topics(chat, {**self.topics(chat), key: int(found[2])})
        return True

    def topic_link(self, key: str) -> str:
        chat, thread = self.resolve(), self.topics().get(key)
        return f"https://t.me/c/{chat[4:]}/{thread}" if thread and chat.startswith("-100") else ""

    async def setup_topics(self, chat_id: str | None = None) -> str:
        """Yetishmayotgan topiclarni ochadi. Muammo bo'lsa egasiga tushunarli matn qaytaradi, hammasi joyida bo'lsa — ""."""
        problem = await self._open_topics(self.resolve(chat_id))
        chat = self.resolve(chat_id)
        self.topic_problems[chat] = problem
        if problem:
            self._topic_tried[chat] = time.monotonic()
        else:
            self._topic_tried.pop(chat, None)
        return problem

    async def _open_topics(self, chat: str) -> str:
        if not self.store or not self.ready(chat):
            return "Avval bot va guruhni ulang."
        async with self._topic_lock:  # ikkita xabar birdan kelsa, topic ikki marta ochilmasin
            have = self.topics(chat)
            if all(k in have for k in self.plan(chat)):
                return ""
            info = await self._call("getChat", {"chat_id": chat})
            if (info.get("result") or {}).get("type") == "group":
                # Guruh supergroup'ga ko'chgan bo'lsa ham getChat eski ID'ga javob beraveradi — ko'chganini yozish amali aytadi
                probe = await self._call("sendChatAction", {"chat_id": chat, "action": "typing"})
                if new_id := (probe.get("parameters") or {}).get("migrate_to_chat_id"):
                    self.migrate(chat, str(new_id))
                    chat = str(new_id)
                    have = self.topics(chat)
                    info = await self._call("getChat", {"chat_id": chat})
            if not info.get("ok"):
                return f"Telegram guruhni ko'rsatmadi: {info.get('description')}"
            if not info["result"].get("is_forum"):
                return "Guruhda topiclar yoqilmagan. Telegram'da guruh sozlamalaridan «Topics» (Mavzular) ni yoqing."
            for key, (name, color, *_) in self.plan(chat).items():
                if key in have:
                    continue
                res = await self._call("createForumTopic", {"chat_id": chat, "name": name[:128], "icon_color": color})
                if not res.get("ok"):
                    return ("Topic ochib bo'lmadi. Botni guruhda admin qiling va «Manage topics» (Mavzularni boshqarish) huquqini bering. "
                            f"Telegram: {res.get('description')}")
                have[key] = res["result"]["message_thread_id"]
                self._save_topics(chat, have)
            return ""

    async def _thread(self, chat: str, topic: str | None) -> int | None:
        if not topic or not self.store:
            return None
        if topic not in self.topics(chat) and time.monotonic() - self._topic_tried.get(chat, -TOPIC_RETRY) >= TOPIC_RETRY:
            problem = await self.setup_topics(chat)
            if problem:
                log.info("Topiclar yo'q, xabarlar guruhning umumiy oqimiga ketadi: %s", problem)
        elif self._topic_lock.locked():
            async with self._topic_lock:  # topiclar hozir ochilyapti — tugashini kutamiz
                pass
        return self.topics(chat).get(topic)

    def migrate(self, old: str, new: str) -> None:
        """Guruh supergroup'ga aylandi (topic yoqilganda ham shunday bo'ladi): ID'si o'zgaradi."""
        if self.migrations.get(old) == new:
            return
        log.warning("Telegram guruh %s → %s ga ko'chdi", old, new)
        self.migrations[old] = new
        if self.on_migrate:
            self.on_migrate(old, new)

    async def send(self, text: str, chat_id: str | None = None, reply_to: int | None = None,
                   buttons: Buttons | None = None, topic: str | None = None, thread: int | None = None,
                   preview: str | None = None) -> int | None:
        """Xabar yuboradi, Telegram message_id qaytaradi (xato bo'lsa None). preview — tagida ko'rinishi chiqadigan havola.
        topic — self.plan() dagi kalit. Topic bo'lmasa, o'chirilgan yoki yopilgan bo'lsa, xabar umumiy oqimga ketadi: lid yo'qolmasin."""
        chat = self.resolve(chat_id)
        if not self.ready(chat_id):
            if not self._warned:  # matn yozilmaydi: ichida mijozning telefon raqami bo'lishi mumkin
                log.warning("Telegram sozlanmagan — lidlar va ogohlantirishlar guruhga ketmayapti (panel → Ulanishlar)")
                self._warned = True
            return None
        self._warned = False
        body = {"chat_id": chat, "text": text, "parse_mode": "HTML", "link_preview_options": _preview(preview)}
        if len(text) > 4000:
            # HTML tegini yarmidan kesib qo'ymaslik uchun oddiy matnga o'tamiz
            body["text"] = html.unescape(re.sub(r"<[^>]+>", "", text))[:4000]
            body.pop("parse_mode")
        if reply_to:
            body["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        markup = _markup(buttons)
        if markup:
            body["reply_markup"] = markup
        thread = thread or await self._thread(chat, topic)
        body["chat_id"] = chat = self.resolve(chat)  # topic ochishda guruh ko'chgani ma'lum bo'lishi mumkin
        if thread:
            body["message_thread_id"] = thread
        for _ in range(4):
            data = await self._call("sendMessage", body)
            if data.get("ok"):
                return data["result"]["message_id"]
            new_id = (data.get("parameters") or {}).get("migrate_to_chat_id")
            if new_id:
                self.migrate(chat, str(new_id))
                body["chat_id"] = chat = str(new_id)
                body.pop("message_thread_id", None)
                continue
            problem = str(data.get("description") or "").lower()
            if "message_thread_id" in body and ("thread" in problem or "topic" in problem):
                old = body.pop("message_thread_id")
                have = self.topics(chat)
                if topic and "closed" not in problem and have.get(topic) == old:  # topic o'chirilgan — yangisini ochamiz
                    self._save_topics(chat, {k: v for k, v in have.items() if k != topic})
                    await self.setup_topics(chat)
                    if new := self.topics(chat).get(topic):
                        body["message_thread_id"] = new
                continue
            log.error("Telegram xato: %s", str(data)[:300])
            return None
        return None

    async def edit(self, chat_id: str, message_id: int, text: str, buttons: Buttons | None = None, preview: str | None = None) -> bool:
        """False — keyinroq qayta urinish kerak (aloqa yoki limit). Matn o'zgarmagan yoki xabar o'chirilgan bo'lsa urinish foydasiz — True."""
        body = {"chat_id": chat_id, "message_id": message_id, "text": text[:4000], "parse_mode": "HTML",
                "link_preview_options": _preview(preview), "reply_markup": _markup(buttons) or {"inline_keyboard": []}}
        res = await self._call("editMessageText", body)
        return bool(res.get("ok")) or res.get("error_code") in (400, 403)

    async def answer_callback(self, callback_id: str, text: str = "", alert: bool = False) -> None:
        """alert — o'zi yo'qolib ketmaydigan oyna: admin xato sababini o'qib ulgurishi uchun."""
        await self._call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:190], "show_alert": alert})

    async def get_me(self) -> dict:
        return (await self._call("getMe", {})).get("result") or {}

    async def get_updates(self, offset: int, timeout: int = 25) -> list[dict]:
        data = await self._call("getUpdates", {"offset": offset, "timeout": timeout,
                                               "allowed_updates": ["message", "my_chat_member", "callback_query"]},
                                timeout=timeout + 10)
        return data.get("result") or [] if data.get("ok") else []

    async def delete_webhook(self) -> dict:
        return await self._call("deleteWebhook", {})

    async def set_webhook(self, url: str, secret: str) -> dict:
        return await self._call("setWebhook", {
            "url": url, "secret_token": secret, "allowed_updates": ["message", "my_chat_member", "callback_query"],
        })


# ===================== Xabar matnlari =====================
def profile_topic(account: dict) -> str:
    """Profil topigining nomi: «📸 Kitoblar · ilmbooks.uz»."""
    name, username = account.get("name") or "", account.get("ig_username") or ""
    return "📸 " + " · ".join(dict.fromkeys(x for x in (name, username) if x))


def _who(conv: dict) -> str:
    username = conv.get("username")
    name = esc(conv.get("name")) if conv.get("name") else ""
    if username:
        return f'{name} (<a href="https://instagram.com/{esc(username)}">@{esc(username)}</a>)'.strip()
    return name or esc(conv.get("igsid") or conv.get("id"))


def _channel(account: dict, kind: str) -> str:
    name = f" ({esc(account.get('name'))})" if account.get("name") else ""
    return f"Instagram · {kind} · @{esc(account.get('ig_username'))}{name}"


def _links(conv: dict) -> list[str]:
    lines = []
    if conv.get("username"):
        lines.append(f'🔗 <b>Suhbat:</b> <a href="https://ig.me/m/{esc(conv["username"])}">Instagram\'da ochish</a>')
    if PANEL_URL and conv.get("id"):
        lines.append(f'🗂 <b>Panel:</b> <a href="{PANEL_URL}/dialog/{quote(str(conv["id"]))}">ochish</a>')
    return lines


def _ago(iso_time: str | None) -> str:
    if not iso_time:
        return ""
    try:
        minutes = int((datetime.now(timezone.utc) - datetime.fromisoformat(iso_time)).total_seconds() // 60)
    except ValueError:
        return ""
    if minutes < 1:
        return "hozirgina"
    if minutes < 60:
        return f"{minutes} daqiqa oldin"
    return f"{minutes // 60} soat oldin" if minutes < 1440 else f"{minutes // 1440} kun oldin"


UNKNOWN = "aniqlanmadi"


def _panel_line(conv_id: str | None) -> list[str]:
    return [f'Suhbat: <a href="{PANEL_URL}/dialog/{quote(str(conv_id))}">Panelda ochish</a>'] if PANEL_URL and conv_id else []


def lead_message(conv_id: str | None, phone: str | None, name: str | None, product: str | None, url: str | None, status: str,
                 duplicate: bool = False, note: str = "") -> str:
    """Lid xabari. duplicate — raqam avval boshqa lid bilan CPA saytga ketgan, note — shu lidning o'zi yuborilgani yoki yuborilmagani."""
    lines = [esc(url)] if url else []
    lines += [f"Mahsulot: {esc(_short(product or UNKNOWN, 200))}",
              f"Ism: <code>{esc(_short(name, 100))}</code>" if name else f"Ism: {UNKNOWN}",
              f"Telefon: <code>{esc(re.sub(r'[^+0-9]', '', phone or ''))}</code>", "",
              f"Holat: {status}"]
    lines += _panel_line(conv_id)
    if duplicate:
        lines += ["", "DIQQAT: bu raqam avval CPA saytga yuborilgan"]
    if note:
        lines += ["", html.escape(note, quote=False)]
    return "\n".join(lines)


CPA_BY_HAND = "CPA SAYTGA YUBORILDI. Ism va telefon tasdiqlandi"


def lead_buttons(lead_id: int, conv_id: str | None = None, site: str | None = None, unsure: bool = False) -> Buttons:
    """site — mahsulot shu CPA saytga bog'langan va oqimi bor: bir bosishda yuboriladi. unsure — oldingi yuborishga javob kelmagan."""
    check = [(text, f"{PANEL_URL}/dialog/{quote(str(conv_id))}?yubor=1") for text in ["Tekshirib yuborish" if site else "Oqim tanlab yuborish"]
             if conv_id and PANEL_URL.startswith("https://")]  # Telegram boshqa manzilli tugmani qabul qilmaydi
    if not site:
        return [row for row in (check, [("CPA saytga yubordim", f"cpa:{lead_id}")]) if row]
    send = ("Qayta yuborish", f"yubor:{lead_id}:q") if unsure else (f"{site}'ga yuborish", f"yubor:{lead_id}")
    return [[send], [*check, ("Qo'lda kiritdim", f"cpa:{lead_id}")]]


def lead_reminder(conv_id: str | None, name: str | None, text: str) -> str:
    return "\n".join([f"JAVOB KERAK: {esc(_short(name or 'Mijoz', 100))} yana yozdi", f'Xabari: "{esc(_short(text, 500))}"', *_panel_line(conv_id)])


def _short(text: str, limit: int = 30) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def handoff_message(account: dict, conv: dict, reason: str, last_text: str) -> str:
    lines = ["🙋 <b>OPERATOR KERAK</b> · AI shu dialogda to'xtadi", "",
             f"👤 <b>Mijoz:</b> {_who(conv)}",
             f"🌐 <b>Kanal:</b> {_channel(account, 'DM')}",
             f"❗ <b>Sabab:</b> {esc(reason)}",
             f"💬 <b>Oxirgi xabar:</b> <i>{esc(last_text[:500])}</i>"]
    lines += _links(conv)
    return "\n".join(lines)


def handoff_buttons(conv_id: str) -> Buttons:
    return [[("✅ Men gaplashdim", f"ho:done:{conv_id}"), ("🤖 AI davom etsin", f"ho:ai:{conv_id}")]]


def gap_message(account: dict, conv: dict | None, question: str, product: dict | None, gap_id: int,
                hits: int = 1, asked_at: str | None = None) -> str:
    lines = ["🧠 <b>AI bu savolga javob topa olmadi</b>", "", f"❓ <b>{esc(question)}</b>"]
    who = []
    if conv:
        who.append(f"@{esc(conv['username'])}" if conv.get("username") else "mijoz")
    who.append("Instagram")
    if asked_at:
        who.append(_ago(asked_at))
    lines.append("👤 " + " · ".join(who))
    lines.append(f"🤖 {esc(account.get('name'))} (@{esc(account.get('ig_username'))})")
    if product:
        lines.append(f"🛍 {esc(product['name'])}")
    if hits > 1:
        lines.append(f"🔁 {hits} marta so'ralgan")
    lines += ["", "✍️ <b>Javobni shu xabarga REPLY qilib yozing</b> — xotiraga saqlanadi, kutayotgan mijozga "
                  "yuboriladi va keyingi safar AI o'zi aytadi.", f"#S{gap_id}"]
    return "\n".join(lines)


def gap_buttons(gap_id: int) -> Buttons:
    return [[("❌ Kerak emas", f"gap:no:{gap_id}"), ("⏰ Keyinroq", f"gap:later:{gap_id}")]]


def gap_saved_message(account: dict, question: str, answer: str, sent: int) -> str:
    tail = f"\n📤 Kutayotgan {sent} ta mijozga yuborildi." if sent else ""
    return (f"✅ <b>Javob berildi</b> · 🤖 {esc(account.get('name'))} · ❓ Savol: «{esc(question[:120])}»\n"
            f"{esc(answer)}{tail}")


MOD_REASON = {"HAQORAT": "haqoratli so'z ishlatilgan", "SALBIY": "salbiy / ayblov mazmuni", "SPAM": "spam yoki reklama"}


def moderation_message(account: dict, username: str | None, text: str, category: str, action: str, permalink: str | None) -> str:
    head = {"yashirildi": "🚫 <b>Salbiy izoh — yashirildi</b>", "o'chirildi": "🗑 <b>Salbiy izoh — o'chirildi</b>"}.get(
        action, f"🛡 <b>Moderatsiya</b> — {esc(action)}")
    lines = [head, "",
             f'👤 <b>Muallif:</b> <a href="https://instagram.com/{esc(username)}">@{esc(username)}</a>',
             f"🌐 <b>Kanal:</b> {_channel(account, 'izoh')}",
             f"💬 <b>Izoh:</b> <i>{esc(text[:500])}</i>",
             f"📌 <b>Sabab:</b> {MOD_REASON.get(category, esc(category))}"]
    if permalink:
        lines.append(f'📝 <b>Post:</b> <a href="{esc(permalink)}">ochish</a>')
    if action == "yashirildi":
        lines += ["", "<i>Izoh ommadan yashirildi (muallif o'zi ko'radi). Xato bo'lsa — «Qayta ochish».</i>"]
    return "\n".join(lines)


def moderation_buttons(account_id: int, comment_id: str, action: str) -> Buttons | None:
    if action != "yashirildi":
        return None
    return [[("↩️ Qayta ochish", f"mod:show:{account_id}:{comment_id}"), ("🗑 O'chirish", f"mod:del:{account_id}:{comment_id}")]]


def stamp(text: str, note: str) -> str:
    """Tugma bosilgandan keyin xabar oxiriga natija qo'shish."""
    return f"{text}\n\n<b>{note}</b>"
