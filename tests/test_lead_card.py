"""Telegram'dagi lid xabari: ko'rinishi, jonli holat, javobsiz qolgan mijoz eslatmasi va CPA tugmasi."""
import asyncio
from datetime import timedelta

import httpx
import pytest

from app import leadcard, telegram as tgfmt
from app.db import conv_key, iso, parse_iso
from app.logic import Agent
from tests.test_flow import BOOKS_IG, _cb, cm, comment_event, dm, msg_event, run, setup  # noqa: F401

URL = "https://domen.uz/product/27"
CPA_DONE = "CPA SAYTGA YUBORILDI. Ism va telefon tasdiqlandi"
DUPLICATE = "DIQQAT: bu raqam avval CPA saytga yuborilgan"


@pytest.fixture
def s(setup, monkeypatch):  # noqa: F811
    monkeypatch.setattr(tgfmt, "PANEL_URL", "https://panel.uz")
    setup["db"].update_product(setup["saodat"], source_url=URL)
    return setup


def silent(s):
    """Jonli holat: test rejimi yoqilgan, ro'yxat bo'sh — AI hech kimga javob bermaydi."""
    acc = s["db"].get_account(s["books"])
    s["db"].update_account(s["books"], settings_yaml=(acc["settings_yaml"] or "") + "\ntest_rejimi:\n  yoqilgan: true\n  usernamelar: []\n")
    s["agent"].reload()


def write(s, text, mid, who="ali", answer=None, **event):
    async def go():
        if answer is not None:
            s["ai"].dm_queue.append(answer)
        await s["agent"].handle_webhook(msg_event(BOOKS_IG, who, text, mid, **event))
        await s["agent"].flush()
    run(go())


def operator(s, text, mid, who="ali"):
    run(s["agent"].handle_webhook(msg_event(BOOKS_IG, BOOKS_IG, text, mid, echo=True, recipient=who)))


def later(s, minutes=3, who="ali"):
    """Vaqt o'tdi: suhbatdagi hamma xabar shuncha daqiqa eskiradi."""
    key = conv_key(s["books"], who)
    for m in s["db"].history(key, 100):
        s["db"]._exec("UPDATE messages SET created_at=? WHERE id=?", (iso(parse_iso(m["created_at"]) - timedelta(minutes=minutes)), m["id"]))


def tick(s):
    return run(s["agent"].refresh_lead_cards())


def card(s):
    """Guruhdagi lid xabarining hozirgi matni va tugmalari."""
    edits = [(e[2], b) for e, b in zip(getattr(s["tg"], "edits", []), getattr(s["tg"], "edit_buttons", [])) if e[1] == 1001]
    return edits[-1] if edits else (s["tg"].sent[0][1], s["tg"].buttons[0])


def status(s):
    return next(x for x in card(s)[0].splitlines() if x.startswith("Holat: ")).removeprefix("Holat: ")


def press(s, data, user=5, msg_id=1001):
    run(s["agent"].handle_telegram_update(_cb(data, msg_id=msg_id, user=user), admin_ids=set()))


# ===================== Ko'rinishi =====================
def test_card_looks_exactly_like_the_sample(s):
    write(s, "olaman, 90 765 43 21", "m1", answer=dm("Rahmat!", name="Malika", product_id=s["saodat"], interest="kitob", region="Buxoro"))
    text, buttons = card(s)
    assert text == (f"{URL}\nMahsulot: Saodat asri\nIsm: <code>Malika</code>\nTelefon: <code>+998907654321</code>\n\n"
                    "Holat: Chatbot javob berdi\n"
                    f'Suhbat: <a href="https://panel.uz/dialog/{s["books"]}%3Aali">Panelda ochish</a>')
    lead = s["db"].list_leads()[0]
    assert buttons == [[("Oqim tanlab yuborish", f"https://panel.uz/dialog/{s['books']}%3Aali?yubor=1")], [("CPA saytga yubordim", f"cpa:{lead['id']}")]]
    assert len(s["tg"].sent) == 1 and not getattr(s["tg"], "edits", [])  # bitta xabar, ortiqcha tahrirsiz


def test_unknown_product_and_instagram_name(s):
    write(s, "+998 (90) 765-43-21", "m1", answer=dm("Rahmat!", interest="Aniqlanmagan mahsulot"))
    text, _ = card(s)
    assert text.startswith("Mahsulot: aniqlanmadi\nIsm: <code>Test Mijoz</code>\nTelefon: <code>+998907654321</code>\n")
    assert "user_ali" not in text and "http" not in text.split("Suhbat:")[0]


def test_customer_text_cannot_break_markup(s):
    write(s, "90 765 43 21", "m1", answer=dm("Rahmat!", name="<b>Ali & Vali", interest="kitob <5>"))
    text, _ = card(s)
    assert "Mahsulot: kitob &lt;5&gt;\nIsm: <code>&lt;b&gt;Ali &amp; Vali</code>" in text


def test_product_comes_from_shared_post_before_conversation(s):
    s["db"].update_account(s["books"], categories="Kitoblar, Bolalar")
    s["agent"].reload()
    conv = s["db"].ensure_conv(s["books"], "ali", "ali", "Ali")
    msg = s["db"].add_message(conv["id"], "user", "[Mijoz post yubordi]")
    s["db"].add_media(msg, "https://scontent.cdninstagram.com/x.jpg", "post", "post-saodat", "Aksiya!")
    write(s, "90 765 43 21", "m1", answer=dm("Rahmat!", product_id=s["grusha"], interest="Boks grusha"))
    assert card(s)[0].startswith(f"{URL}\nMahsulot: Saodat asri\n")
    # AI'ning o'z xotirasi (javoblari) o'zgarmaydi
    assert s["db"].get_conv(conv["id"])["lead_data"]["product_id"] == s["grusha"]


def test_product_comes_from_post_caption_when_post_is_not_linked(s):
    silent(s)
    conv = s["db"].ensure_conv(s["books"], "ali", "ali", "Ali")
    msg = s["db"].add_message(conv["id"], "user", "[Mijoz post yubordi]")
    s["db"].add_media(msg, "https://scontent.cdninstagram.com/x.jpg", "post", "boshqa", "SAODAT ASRI — 4 kitobli to'plam. Narxi 269 000")
    write(s, "90 765 43 21", "m1")
    assert card(s)[0].startswith(f"{URL}\nMahsulot: Saodat asri\n")


def test_product_comes_from_clicked_ad(s):
    silent(s)
    ev = msg_event(BOOKS_IG, "ali", "Salom", "m1")
    ev["entry"][0]["messaging"][0]["message"]["referral"] = {
        "ad_id": "77", "source": "ADS", "type": "OPEN_THREAD", "ads_context_data": {"ad_title": "Saodat asri to'plami", "photo_url": "https://x"}}
    run(s["agent"].handle_webhook(ev))
    write(s, "90 765 43 21", "m2")
    assert card(s)[0].startswith(f"{URL}\nMahsulot: Saodat asri\n")


def test_product_comes_from_commented_post(s):
    s["ai"].comment_queue.append(cm("NEYTRAL"))
    run(s["agent"].handle_webhook(comment_event(BOOKS_IG, "k1", "ali", "ali_uz", "+998 90 765 43 21", media="post-saodat")))
    text, _ = card(s)
    assert text.startswith(f"{URL}\nMahsulot: Saodat asri\nIsm: <code>Test Mijoz</code>\n")  # ismi Instagram'dan so'raldi


def test_product_and_name_written_by_customer_while_ai_is_silent(s):
    silent(s)
    write(s, "Саодат асри борми", "m1")
    write(s, "Исмим Зуҳра, 90 765 43 21", "m2")
    assert card(s)[0].startswith(f"{URL}\nMahsulot: Saodat asri\nIsm: <code>Зуҳра</code>\n")


CATALOG = ["Saodat asri", "Saodat asri qissalari (1ta kitobda)", "Qalbimda Qur'on pazllari", "Bolalar uychasi (palatka)", "Smart Zikr Ring (Uzuk)",
           "iQIBLA Zikr Ring Jood", "Soyali Qur’oni Karim", "Katta Soyali Qur'on (24x35)", "Yashil Kitob - Muammar Qazzofiy", "O'smir -Dostoyevski",
           "Islomiy nabor", "Islomiy nabor (47)", "Bolalar uchun nabor"]


@pytest.mark.parametrize("text,name", [
    ("Qalbimda qur’on pazillari ✨ Qur’on suralarini o‘rganish", "Qalbimda Qur'on pazllari"),
    ("Bolalar uchun uycha-palatka 🏠 Farzandingizga", "Bolalar uychasi (palatka)"),
    ("Uycha palatka", "Bolalar uychasi (palatka)"), ("bolalar nabori", "Bolalar uchun nabor"), ("nabor bormi", None),
    ("SMART ZIKR RING — UZUKLI TASBEH", "Smart Zikr Ring (Uzuk)"),
    ("saodat asri qissalari kerak", "Saodat asri qissalari (1ta kitobda)"),
    ("Қалбимда Қуръон пазллари борми", "Qalbimda Qur'on pazllari"),
    ("SOYALI QUR’ON HUSNIXATI — yozib o‘rganish", None),
    ("yashil rangi bormi", None), ("o'smir bolaga", None), ("islomiy nabor", None), ("Salom, narxi qancha", None), ("", None)])
def test_finding_product_in_text(text, name):
    found = leadcard.find_product(text, [{"id": i, "name": n} for i, n in enumerate(CATALOG)])
    assert (found or {}).get("name") == name


# ===================== Holat =====================
def test_waiting_after_two_minutes_then_operator_answers(s):
    silent(s)
    write(s, "narxi qancha? 90 765 43 21", "m1")
    later(s)
    tick(s)
    assert status(s) == "JAVOB KERAK"
    operator(s, "269 000 so'm", "o1")
    tick(s)
    assert status(s) == "Operator javob berdi"
    write(s, "dastavka bormi", "m2")
    tick(s)
    assert status(s) == "Operator javob berdi"  # hali 2 daqiqa o'tmagan
    later(s)
    tick(s)
    assert status(s) == "JAVOB KERAK"


def test_unchanged_card_is_not_edited(s):
    write(s, "90 765 43 21", "m1", answer=dm("Rahmat!"))
    for _ in range(3):
        tick(s)
    assert not getattr(s["tg"], "edits", [])


def test_goodbye_ends_conversation_only_without_open_question(s):
    write(s, "90 765 43 21", "m1", answer=dm("Qabul qilindi."))
    write(s, "Katta rahmat, xayr", "m2", answer=dm("Arzimaydi!"))
    tick(s)
    assert status(s) == "Suhbat tugadi"
    write(s, "Aytgancha, muqovasi qattiqmi?", "m3", answer=dm("Aniqlab beraman.", unknown_question="Muqovasi qattiqmi?"))
    write(s, "Rahmat", "m4", answer=dm("Marhamat!"))
    tick(s)
    assert status(s) == "Chatbot javob berdi"  # savoli egasidan hali aniqlanmagan


def test_goodbye_after_ignored_question_still_needs_answer(s):
    silent(s)
    write(s, "90 765 43 21", "m1")
    operator(s, "Qabul qilindi", "o1")
    write(s, "Rahmat", "m2")
    tick(s)
    assert status(s) == "Suhbat tugadi"
    write(s, "qachon keladi?", "m3")
    write(s, "rahmat", "m4")
    later(s)
    tick(s)
    assert status(s) == "JAVOB KERAK"


@pytest.mark.parametrize("text,bye", [
    ("Rahmat", True), ("raxmat aka", True), ("Катта рахмат!", True), ("Ok, rahmat sizga 🙏", True), ("Xayr, sog' bo'ling", True), ("Спасибо", True),
    ("Raxmat Alloh rozi boʻlsin", True), ("Rahmat, qachon keladi", False), ("Rahmat?", False), ("Rahmat kerak emas", False), ("Ok", False),
    ("[Mijoz rasm yubordi]", False), ("🙏", False), ("", False)])
def test_goodbye_words(text, bye):
    assert leadcard.is_farewell(text) is bye


def test_status_survives_restart_and_failed_edit(s):
    silent(s)
    write(s, "90 765 43 21", "m1")
    operator(s, "Salom", "o1")
    orig = s["tg"].edit

    async def down(*_, **__):
        return False
    s["tg"].edit = down
    tick(s)
    s["tg"].edit = orig
    s["agent"] = Agent(s["db"], s["tg"], s["ai"], lambda acc: s["ig_books"], debounce=0.01)
    tick(s)
    assert status(s) == "Operator javob berdi"


def test_old_leads_are_left_alone(s):
    conv = s["db"].ensure_conv(s["books"], "eski", "eski")
    s["db"].add_message(conv["id"], "user", "narxi? 90 111 22 33")
    n = s["db"].add_lead(s["books"], conv["id"], "+998901112233", {}, "dm")
    s["db"].mark_lead_sent(n, "-100main", 7)
    later(s, who="eski")
    tick(s)
    assert s["tg"].sent == [] and not getattr(s["tg"], "edits", [])


def test_corrected_phone_updates_same_message(s):
    silent(s)
    write(s, "90 765 43 21", "m1")
    write(s, "uzr, 91 222 33 44", "m2")
    assert "<code>+998912223344</code>" in card(s)[0] and len(s["tg"].sent) == 1


def test_corrected_phone_while_operator_is_talking(s):
    write(s, "90 765 43 21", "m1", answer=dm("Rahmat!"))
    operator(s, "Salom, raqamingiz o'chiq", "o1")
    write(s, "91 222 33 44", "m2")
    assert "<code>+998912223344</code>" in card(s)[0] and len(s["tg"].sent) == 1


def test_simulator_shows_the_same_card(s):
    s["ai"].dm_queue.append(dm("Rahmat!", product_id=s["saodat"], name="Malika"))
    out = run(s["agent"].simulate_dm(s["agent"].profiles[s["books"]], [{"role": "user", "text": "olaman 90 765 43 21"}], {}))
    assert out["events"][0]["html"] == (f"{URL}\nMahsulot: Saodat asri\nIsm: <code>Malika</code>\nTelefon: <code>+998907654321</code>\n\n"
                                        "Holat: Chatbot javob berdi")


# ===================== Eslatma =====================
def test_one_reminder_when_customer_writes_again_and_is_ignored(s):
    silent(s)
    write(s, "90 765 43 21", "m1")
    later(s)
    tick(s)
    assert len(s["tg"].sent) == 1  # lidning o'zi yetarli, mijoz hali qayta yozmagan
    write(s, "Qani <javob>?", "m2")
    tick(s)
    assert len(s["tg"].sent) == 1  # 2 daqiqa o'tmagan
    later(s)
    tick(s)
    chat, text, reply_to = s["tg"].sent[1]
    assert (chat, reply_to) == ("-100main", 1001)
    assert text == ("JAVOB KERAK: Test Mijoz yana yozdi\nXabari: \"Qani &lt;javob&gt;?\"\n"
                    f'Suhbat: <a href="https://panel.uz/dialog/{s["books"]}%3Aali">Panelda ochish</a>')
    write(s, "Allo", "m3")
    later(s)
    tick(s)
    assert len(s["tg"].sent) == 2  # bitta eslatma
    operator(s, "Uzr, keldim", "o1")
    write(s, "Dastavka nechpul", "m4")
    later(s)
    tick(s)
    assert len(s["tg"].sent) == 3 and "Dastavka nechpul" in s["tg"].sent[2][1]  # javobdan keyin yana tashlab qo'yildi


def test_no_reminder_when_chatbot_answers_or_customer_says_goodbye(s):
    write(s, "90 765 43 21", "m1", answer=dm("Rahmat!"))
    write(s, "dastavka bormi", "m2", answer=dm("Bor."))
    later(s)
    tick(s)
    silent(s)
    write(s, "rahmat", "m3")
    later(s)
    tick(s)
    assert len(s["tg"].sent) == 1 and status(s) == "Suhbat tugadi"


def test_reminder_is_retried_when_telegram_is_down(s):
    silent(s)
    write(s, "90 765 43 21", "m1")
    write(s, "Allo", "m2")
    later(s)
    orig = s["tg"].send

    async def down(*_, **__):
        return None
    s["tg"].send = down
    tick(s)
    s["tg"].send = orig
    tick(s)
    tick(s)
    assert len(s["tg"].sent) == 2


# ===================== CPA tugmasi =====================
def test_cpa_press_removes_button_for_good(s):
    silent(s)
    write(s, "90 765 43 21", "m1")
    n = s["db"].list_leads()[0]["id"]
    press(s, f"cpa:{n}")
    text, buttons = card(s)
    assert text.endswith(f"\n\n{CPA_DONE}") and not buttons
    operator(s, "Salom", "o1")
    tick(s)
    text, buttons = card(s)
    assert status(s) == "Operator javob berdi" and text.endswith(CPA_DONE) and not buttons
    press(s, f"cpa:{n}", user=6)
    assert "avval" in s["tg"].toasts[-1].lower() and s["db"].get_lead(n)["cpa_by"] == "Ali"


def test_two_admins_at_once_and_running_refresh(s):
    """Holat yangilanayotgan paytda bosilsa ham tugma qaytib chiqmaydi."""
    silent(s)
    write(s, "90 765 43 21", "m1")
    operator(s, "Salom", "o1")
    n, a, orig = s["db"].list_leads()[0]["id"], s["agent"], s["tg"].edit
    order = []

    async def slow(*args, **kw):
        if not order:
            order.append(1)
            await asyncio.sleep(0.05)
        return await orig(*args, **kw)
    s["tg"].edit = slow

    async def go():
        cb = lambda: a.handle_telegram_update(_cb(f"cpa:{n}"), admin_ids=set())  # noqa: E731
        await asyncio.gather(a.refresh_lead_cards(), cb(), cb())
    run(go())
    text, buttons = card(s)
    assert CPA_DONE in text and not buttons
    assert sum("avval" in t.lower() for t in s["tg"].toasts) == 1


def test_cpa_press_is_only_for_admins(s):
    write(s, "90 765 43 21", "m1", answer=dm("Rahmat!"))
    n = s["db"].list_leads()[0]["id"]
    run(s["agent"].handle_telegram_update(_cb(f"cpa:{n}"), admin_ids={"99"}))
    assert not s["db"].get_lead(n)["cpa_at"]


def test_number_already_sent_to_cpa_is_flagged(s):
    write(s, "90 765 43 21", "m1", answer=dm("Rahmat!"))
    write(s, "90 111 11 11", "x1", who="vali", answer=dm("Rahmat!"))
    assert DUPLICATE not in s["tg"].sent[1][1]
    press(s, f"cpa:{s['db'].list_leads()[-1]['id']}")
    write(s, "90 765 43 21", "y1", who="gani", answer=dm("Rahmat!"))
    text = s["tg"].sent[2][1]
    assert DUPLICATE in text.splitlines() and s["tg"].buttons[2]
    tick(s)
    assert DUPLICATE not in card(s)[0]  # birinchi lidning o'zi takror emas


def test_open_lead_with_same_number_gets_warning_after_press(s):
    write(s, "90 765 43 21", "m1", answer=dm("Rahmat!"))
    write(s, "90 765 43 21", "y1", who="gani", answer=dm("Rahmat!"))
    second = s["db"].list_leads()[0]["id"]
    press(s, f"cpa:{second}", msg_id=1002)
    assert DUPLICATE in card(s)[0]


def test_number_changed_after_cpa_becomes_new_lead(s):
    """CPA saytga eski raqam ketgan: yangi raqam uchun tugmali yangi xabar kerak."""
    write(s, "90 765 43 21", "m1", answer=dm("Rahmat!"))
    press(s, f"cpa:{s['db'].list_leads()[0]['id']}")
    write(s, "uzr, 91 222 33 44", "m2", answer=dm("Yangiladik"))
    assert "<code>+998912223344</code>" in s["tg"].sent[1][1] and s["tg"].buttons[1] and DUPLICATE not in s["tg"].sent[1][1]
    assert "<code>+998907654321</code>" in card(s)[0]
    assert s["ig_books"].dms[-1][1] == "Yangiladik"  # mijozga javob o'zgarmadi


def test_lead_is_not_sent_twice_while_first_send_is_running(s):
    orig = s["tg"].send

    async def slow(*args, **kw):
        await asyncio.sleep(0.05)
        return await orig(*args, **kw)
    s["tg"].send = slow
    silent(s)

    async def go():
        task = asyncio.create_task(s["agent"].handle_webhook(msg_event(BOOKS_IG, "ali", "90 765 43 21", "m1")))
        await asyncio.sleep(0.02)
        assert await s["agent"].retry_unsent_leads() == 0
        await task
    run(go())
    assert len(s["tg"].sent) == 1


def test_buttons_on_old_messages_still_work(s):
    write(s, "90 765 43 21", "m1", answer=dm("Rahmat!"))
    n = s["db"].list_leads()[0]["id"]
    press(s, f"lead:sold:{n}")
    assert s["db"].get_lead(n)["status"] == "sotildi" and s["tg"].toasts[-1] == "Belgilandi ✓"
    assert "Sotildi" not in card(s)[0] and card(s)[1][-1] == [("CPA saytga yubordim", f"cpa:{n}")]


def test_edit_tells_whether_to_try_again():
    reply = {}
    t = tgfmt.Telegram("TOKEN", "-100main")
    t.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(400, json=reply)))
    for body, done in (({"ok": True, "result": {}}, True), ({"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"}, True),
                       ({"ok": False, "error_code": 400, "description": "Bad Request: message to edit not found"}, True),
                       ({"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 5"}, False),
                       ({"ok": False, "description": "ulanmadi"}, False)):
        reply.clear()
        reply.update(body)
        assert run(t.edit("-100main", 5, "x")) is done


# ===================== AI jim payt qoldirilgan birinchi raqam =====================
def leads(s):
    return [(x["phone"], x["tg_sent"]) for x in s["db"].list_leads()]


PHONE = "+998907654321"


def test_first_phone_while_operator_is_talking_becomes_lead(s):
    write(s, "salom", "m1", answer=dm("Assalomu alaykum!"))
    operator(s, "Raqamingizni yozing", "o1")
    write(s, "90 765 43 21", "m2")
    write(s, "90 765 43 21", "m3")
    assert leads(s) == [(PHONE, 1)] and status(s) == "Operator javob berdi"
    assert len(s["ig_books"].dms) == 1 and len(s["ai"].calls) == 1  # mijozga hech narsa yozilmadi


def test_first_phone_when_ai_is_off_for_dialog(s):
    write(s, "salom", "m1", answer=dm("Assalomu alaykum!"))
    s["db"].update_conv(conv_key(s["books"], "ali"), ai_enabled=0)
    write(s, "90 765 43 21", "m2")
    assert leads(s) == [(PHONE, 1)]


@pytest.mark.parametrize("panel", [False, True])
def test_operator_writes_before_chatbot_manages_to_answer(s, panel):
    """Raqam keldi, AI hali javob yozmasidan operator yozib qo'ydi."""
    s["agent"].debounce = 1  # echo tekshiruvi 0.5 soniya oladi

    async def go():
        a = s["agent"]
        await a.handle_webhook(msg_event(BOOKS_IG, "ali", "90 765 43 21", "m1"))
        if panel:
            await a.send_operator_message(conv_key(s["books"], "ali"), "Rahmat")
        else:
            await a.handle_webhook(msg_event(BOOKS_IG, BOOKS_IG, "Rahmat", "o1", echo=True, recipient="ali"))
        await a.flush()
    run(go())
    assert leads(s) == [(PHONE, 1)] and s["ai"].calls == [] and len(s["tg"].sent) == 1


@pytest.mark.parametrize("phone_first", [True, False])
def test_operator_writes_while_chatbot_is_writing(s, phone_first):
    a, ai = s["agent"], s["ai"]
    orig = ai.dm_reply

    async def slow(*args):
        await asyncio.sleep(1)
        return await orig(*args)
    ai.dm_reply = slow
    ai.dm_queue.append(dm("Rahmat!"))

    async def go():
        await a.handle_webhook(msg_event(BOOKS_IG, "ali", "90 765 43 21" if phone_first else "salom", "m1"))
        await asyncio.sleep(0.1)
        if not phone_first:
            await a.handle_webhook(msg_event(BOOKS_IG, "ali", "90 765 43 21", "m2"))
        await a.handle_webhook(msg_event(BOOKS_IG, BOOKS_IG, "Men javob beraman", "o1", echo=True, recipient="ali"))
        await a.flush()
    run(go())
    assert leads(s) == [(PHONE, 1)] and len(s["tg"].sent) == 1


def test_phone_after_reply_limit_becomes_lead(s):
    write(s, "salom", "m1", answer=dm("Assalomu alaykum!"))
    s["db"].update_conv(conv_key(s["books"], "ali"), ai_replies=10)
    write(s, "90 765 43 21", "m2")
    assert leads(s) == [(PHONE, 1)]


def test_phone_waiting_for_broken_ai_is_not_lost(s):
    """AI ishlamay turganda raqam keldi, keyin operator yozdi yoki AI bu xabarga javob tuza olmadi."""
    s["ai"].dm_queue.append(None)
    write(s, "90 765 43 21", "m1")
    assert leads(s) == []  # AI tiklangach o'zi javob berib, lid qiladi
    operator(s, "Salom", "o1")
    assert leads(s) == [(PHONE, 1)]
    s["ai"].unavailable = False
    s["agent"].reset_ai_backoff()
    s["db"].update_conv(s["db"].ensure_conv(s["books"], "vali", "vali")["id"], reply_tries=2)
    s["ai"].dm_queue.append(None)
    write(s, "91 222 33 44", "v1", who="vali")
    assert leads(s)[0] == ("+998912223344", 1)


def test_phone_is_not_lost_when_reply_is_no_longer_possible(s):
    s["ai"].dm_queue.append(None)
    write(s, "90 765 43 21", "m1")
    s["agent"].reset_ai_backoff()
    later(s, 24 * 60)
    s["db"].update_conv(conv_key(s["books"], "ali"), reply_due=iso(parse_iso("2026-01-01T00:00:00+00:00")))
    run(s["agent"].retry_replies())
    assert leads(s) == [(PHONE, 1)]


def test_link_preview_is_shown_only_when_asked():
    seen, t = [], tgfmt.Telegram("TOKEN", "-1")

    def server(r):
        seen.append(__import__("json").loads(r.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
    t.http = httpx.AsyncClient(transport=httpx.MockTransport(server))
    run(t.send("a", preview="https://shoxmarket.uz/link/x"))
    run(t.edit("-1", 1, "a", preview="https://shoxmarket.uz/link/x"))
    run(t.send("b"))
    assert [b["link_preview_options"].get("url") for b in seen] == ["https://shoxmarket.uz/link/x"] * 2 + [None]
    assert seen[2]["link_preview_options"]["is_disabled"] and "disable_web_page_preview" not in seen[0]
