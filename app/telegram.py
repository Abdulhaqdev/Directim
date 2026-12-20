"""Telegram: lidlar, savollar, ogohlantirishlar — tugmalar bilan (Sotildi/Bo'lmadi, Kerak emas/Keyinroq, Qayta ochish)."""
from __future__ import annotations

import html
import time
import json
import asyncio
import logging
import re
from datetime import datetime, timezone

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


# Standart topiclar (alohida guruh yoki «turi bo'yicha» tanlangan profil): nomi, belgisi rangi (Telegram faqat 6 ta rangga ruxsat beradi), nima kelishi
TOPICS: dict[str, tuple[str, int, str]] = {
    "lid": ("🟢 Lidlar", 0x8EEE98, "Raqam qoldirgan mijozlar. «Sotildi» va «Bo'lmadi» tugmalari bilan."),
    "operator": ("🙋 Operator kerak", 0xFB6F5F, "Mijoz odam bilan gaplashmoqchi. «AI davom etsin» tugmasi bilan."),
    "savol": ("❓ Savollar", 0xFFD67E, "AI javobini bilmagan savollar. Reply qilib javob yozasiz."),
    "izoh": ("🛡 Salbiy izohlar", 0xCB86DB, "Haqorat va spam izohlar. «Qayta ochish» tugmasi bilan."),
    "tizim": ("⚠️ Tizim", 0x6FB9F0, "Xatolar va hisobotlar, masalan Instagram tokeni ishlamay qolsa."),
}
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
                   buttons: Buttons | None = None, topic: str | None = None, thread: int | None = None) -> int | None:
        """Xabar yuboradi, Telegram message_id qaytaradi (xato bo'lsa None).
        topic — self.plan() dagi kalit. Topic bo'lmasa, o'chirilgan yoki yopilgan bo'lsa, xabar umumiy oqimga ketadi: lid yo'qolmasin."""
        chat = self.resolve(chat_id)
        if not self.ready(chat_id):
            if not self._warned:  # matn yozilmaydi: ichida mijozning telefon raqami bo'lishi mumkin
                log.warning("Telegram sozlanmagan — lidlar va ogohlantirishlar guruhga ketmayapti (panel → Ulanishlar)")
                self._warned = True
            return None
        self._warned = False
        body = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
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

    async def edit(self, chat_id: str, message_id: int, text: str, buttons: Buttons | None = None) -> bool:
        body = {"chat_id": chat_id, "message_id": message_id, "text": text[:4000], "parse_mode": "HTML",
                "disable_web_page_preview": True, "reply_markup": _markup(buttons) or {"inline_keyboard": []}}
        return bool((await self._call("editMessageText", body)).get("ok"))

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        await self._call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:190]})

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
        from urllib.parse import quote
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


TEMPERATURE = {"issiq": "🔥 TEZKOR", "iliq": "🌤 Iliq", "sovuq": "❄️ Sovuq"}


def lead_message(account: dict, conv: dict, data: dict, source: str, update: bool = False) -> str:
    kind = {"dm": "DM", "comment": "komment", "followup": "DM", "xotira": "DM"}.get(source, source)
    temp = TEMPERATURE.get(data.get("temperature") or "", "")
    head = "ℹ️ <b>LID YANGILANDI</b>" if update else "🟢 <b>LEAD</b>" + (f" · {temp}" if temp else "") + " · 📞 Yangi mijoz raqami!"
    lines = [head, "",
             f"👤 <b>Mijoz:</b> {_who(conv)}",
             f"📞 <b>Telefon:</b> {esc(data.get('phone') or conv.get('phone'))}",
             f"🌐 <b>Kanal:</b> {_channel(account, kind)}"]
    if data.get("interest"):
        lines.append(f"🛍 <b>Qiziqish:</b> {esc(data['interest'])}")
    if data.get("for_whom"):
        lines.append(f"🎯 <b>Kim uchun:</b> {esc(data['for_whom'])}")
    if data.get("region"):
        lines.append(f"📍 <b>Viloyat:</b> {esc(data['region'])}")
    if data.get("summary"):
        lines.append(f"📝 <b>Xulosa:</b> <i>{esc(data['summary'][:400])}</i>")
    if data.get("lead_reason"):
        lines.append(f"⚡ <b>Sabab:</b> <i>{esc(data['lead_reason'][:200])}</i>")
    lines += _links(conv)
    if not update:
        lines += ["", "<i>Mijozga qo'ng'iroq qiling va natijani tugma bilan belgilang.</i>"]
    return "\n".join(lines)


def lead_buttons(lead_id: int) -> Buttons:
    return [[("💰 Sotildi", f"lead:sold:{lead_id}"), ("🚫 Bo'lmadi", f"lead:lost:{lead_id}")]]


def market_buttons(lead_id: int, product: dict | None, orders: list[dict]) -> Buttons:
    """Shoxmarket tugmalari. product — hozir yuborishga tayyor mahsulot (bo'lmasa tanlash taklif qilinadi).
    Mahsulot raqami tugmaning ichida: kartada nima ko'rinsa, aynan o'sha ketadi."""
    rows: Buttons = [[(f"🔁 Qayta yuborish: {_short(o['product_name'])}", f"mk:force:{lead_id}:{o['product_id']}")]
                     for o in orders if o["status"] == "noaniq"]
    if product:
        rows.append([(f"🛒 Shoxmarket: {_short(product['name'])}", f"mk:send:{lead_id}:{product['id']}")])
        rows.append([("🔄 Boshqa mahsulot", f"mk:pick:{lead_id}:0"), ("📦 Tugagan", f"mk:out:{lead_id}:{product['id']}")])
    else:
        label = "➕ Yana mahsulot" if any(o["status"] == "yuborildi" for o in orders) else "🛒 Shoxmarket: mahsulotni tanlash"
        rows.append([(label, f"mk:pick:{lead_id}:0")])
    return rows


def market_list_buttons(lead_id: int, products: list[dict], page: int, size: int = 8) -> Buttons:
    pages = max(1, -(-len(products) // size))
    page = min(max(page, 0), pages - 1)
    rows: Buttons = [[(_short(p["name"], 44), f"mk:set:{lead_id}:{p['id']}")] for p in products[page * size:(page + 1) * size]]
    nav = ([("◀️", f"mk:pick:{lead_id}:{page - 1}")] if page else []) + ([("▶️", f"mk:pick:{lead_id}:{page + 1}")] if page < pages - 1 else [])
    return rows + ([nav] if nav else []) + [[("↩️ Orqaga", f"mk:back:{lead_id}")]]


def market_lines(orders: list[dict], warning: str = "") -> list[str]:
    """Lid kartasidagi Shoxmarket holati."""
    out = []
    for o in orders:
        name, who = esc(o["product_name"]), esc(o.get("sent_by") or "")
        if o["status"] == "yuborildi":
            out.append(f"🛒 Shoxmarket'ga yuborildi: «{name}»" + (f" #{esc(o['market_id'])}" if o.get("market_id") else "") + f" — {who}")
        elif o["status"] == "noaniq":
            out.append(f"⚠️ «{name}»: Shoxmarket'dan javob kelmadi. Avval panelida tekshiring — {who}")
        elif o["status"] == "xato":
            out.append(f"⚠️ «{name}» yuborilmadi: {esc(o.get('message') or 'sababi aytilmadi')} — {who}")
    if warning:
        out.append(f"⚠️ Shoxmarket: {esc(warning)}")
    return out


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
    text = re.sub(r"\n\n<i>Mijozga qo'ng'iroq qiling.*?</i>$", "", text, flags=re.S)
    return f"{text}\n\n<b>{note}</b>"
