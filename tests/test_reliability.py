"""Ishonchlilik testlari: AI/Telegram/sayt ishlamay qolganda mijoz, lid va katalog yo'qolmasligi kerak."""
import asyncio
import json
import sqlite3
from datetime import timedelta

import httpx2
import pytest

from app import catalog, scraper
from app.ai import AI
from app.db import DB, conv_key, iso, now
from app.instagram import IGError, Instagram
from app.telegram import Telegram
from tests.test_flow import (BOOKS_IG, HOME_HTML, PRODUCT_HTML, FakeFetcher, _cb, cm, comment_event, dm, msg_event, run,
                             setup)  # noqa: F401 — setup fixture


def break_ai(ai, unavailable=True):
    """AI javob bermaydigan holat. Qaytarilgan funksiya AI'ni tiklaydi."""
    orig = ai.dm_reply, ai.classify_comment

    async def none(*_):
        ai.unavailable = unavailable
        return None

    ai.dm_reply = ai.classify_comment = none
    ai.last_error = "Claude API xato 403"

    def restore():
        ai.dm_reply, ai.classify_comment = orig

    return restore


def age_due(db, minutes=5):
    db._exec("UPDATE conversations SET reply_due=? WHERE reply_due IS NOT NULL", (iso(now() - timedelta(minutes=minutes)),))


async def write(s, customer, text, mid):
    await s["agent"].handle_webhook(msg_event(BOOKS_IG, customer, text, mid))
    await s["agent"].flush()


# ===================== AI ishlamay qolganda: Direct =====================
def test_unanswered_dm_is_answered_after_ai_recovers(setup):
    a, ai, db, ig = setup["agent"], setup["ai"], setup["db"], setup["ig_books"]

    async def scenario():
        restore = break_ai(ai)
        await write(setup, "c1", "narxi qancha?", "m1")
        assert ig.dms == []
        restore()
        a.reset_ai_backoff()
        age_due(db)
        ai.dm_queue.append(dm("269 000 so'm"))
        assert await a.retry_replies() == 1
        assert await a.retry_replies() == 0  # ikkinchi marta yozmaydi

    run(scenario())
    assert ig.dms == [("c1", "269 000 so'm")]


def test_reply_lost_on_restart_is_sent_later(setup):
    """Server debounce paytida o'chib qoldi: xabar bazada, lekin javob vazifasi yo'qolgan."""
    a, ai, db, ig = setup["agent"], setup["ai"], setup["db"], setup["ig_books"]

    async def scenario():
        a.debounce = 60
        await a.handle_webhook(msg_event(BOOKS_IG, "c1", "salom", "m1"))
        for t in list(a._tasks):
            t.cancel()
        await asyncio.sleep(0)
        a._pending.clear()
        a.debounce = 0.01
        age_due(db)
        ai.dm_queue.append(dm("Assalomu alaykum!"))
        assert await a.retry_replies() == 1

    run(scenario())
    assert len(ig.dms) == 1


def test_empty_ai_reply_is_not_retried(setup):
    """AI ataylab javob yozmagan bo'lsa — bu xato emas."""
    a, ai, db = setup["agent"], setup["ai"], setup["db"]

    async def scenario():
        ai.dm_queue.append(dm(""))
        await write(setup, "c1", "ok", "m1")
        age_due(db)
        assert await a.retry_replies() == 0

    run(scenario())
    assert len(ai.calls) == 1


def test_no_retry_when_operator_took_over_or_window_closed(setup):
    a, ai, db, ig = setup["agent"], setup["ai"], setup["db"], setup["ig_books"]

    async def scenario():
        restore = break_ai(ai)
        for c in ("c1", "c2"):
            await write(setup, c, "narxi?", f"m-{c}")
        restore()
        a.reset_ai_backoff()
        await a.handle_webhook(msg_event(BOOKS_IG, BOOKS_IG, "Men javob beraman", "op1", echo=True, recipient="c1"))
        db._exec("UPDATE messages SET created_at=? WHERE conv_id=?", (iso(now() - timedelta(days=2)), conv_key(setup["books"], "c2")))
        age_due(db)
        assert await a.retry_replies() == 0

    run(scenario())
    assert ig.dms == []


def test_ai_outage_does_not_hammer_api(setup):
    a, ai, db = setup["agent"], setup["ai"], setup["db"]
    calls = []

    async def scenario():
        break_ai(ai)
        for c in ("c1", "c2", "c3"):
            await write(setup, c, "narxi?", f"m-{c}")
        down = ai.dm_reply

        async def counting(*args):
            calls.append(1)
            return await down(*args)

        ai.dm_reply = counting
        age_due(db)
        a.reset_ai_backoff()
        await a.retry_replies()
        await a.retry_replies()

    run(scenario())
    assert len(calls) == 1  # birinchi xatodayoq to'xtaydi, keyin tanaffus


def test_unanswerable_dialog_goes_to_operator_and_does_not_block_others(setup):
    a, ai, db, tg = setup["agent"], setup["ai"], setup["db"], setup["tg"]

    async def scenario():
        break_ai(ai, unavailable=False)  # xizmat ishlayapti, faqat shu dialogga javob tuzilmayapti
        await write(setup, "bad", "???", "m1")
        for _ in range(5):
            age_due(db)
            await a.retry_replies()

    run(scenario())
    assert sum("OPERATOR KERAK" in t for t in tg.texts()) == 1
    assert db.get_conv(conv_key(setup["books"], "bad"))["reply_due"] is None


def test_owner_answer_sent_verbatim_when_ai_fails(setup):
    a, ai, db, ig = setup["agent"], setup["ai"], setup["db"], setup["ig_books"]

    async def scenario():
        ai.dm_queue.append(dm("Aniqlayman", unknown_question="Qog'ozi qanaqa?"))
        await write(setup, "v1", "qog'ozi qanaqa?", "m1")
        break_ai(ai)
        assert await a.answer_gap(db.list_gaps()[0]["id"], "Oq ofset qog'oz") == 1

    run(scenario())
    assert ig.dms[-1] == ("v1", "Oq ofset qog'oz")


def test_followup_not_spent_while_ai_is_down(setup):
    a, ai, db = setup["agent"], setup["ai"], setup["db"]

    async def scenario():
        ai.dm_queue.append(dm("269 000 so'm"))
        await write(setup, "c7", "narxi?", "m1")
        db.update_conv(conv_key(setup["books"], "c7"), last_bot_at=iso(now() - timedelta(minutes=200)),
                       last_user_at=iso(now() - timedelta(minutes=205)))
        restore = break_ai(ai)
        assert await a.run_followups() == 0
        restore()
        a.reset_ai_backoff()
        ai.dm_queue.append(dm("Eslatma"))
        assert await a.run_followups() == 1

    run(scenario())


# ===================== AI ishlamay qolganda: kommentlar =====================
def test_comment_is_processed_after_ai_recovers(setup):
    a, ai, db, ig, tg = setup["agent"], setup["ai"], setup["db"], setup["ig_books"], setup["tg"]

    async def scenario():
        restore = break_ai(ai)
        await a.handle_webhook(comment_event(BOOKS_IG, "k1", "u1", "ali", "narxi?"))
        restore()
        a.reset_ai_backoff()
        ai.comment_queue.append(cm("SAVOL", "✅ Direct'ga yozdik", "269 000 so'm"))
        assert await a.retry_comments() == 1
        assert await a.retry_comments() == 0

    run(scenario())
    assert ig.private == [("k1", "269 000 so'm")]
    assert db.get_comment("k1")["category"] == "SAVOL"
    assert any("AI javob bermadi" in t for t in tg.texts())  # egasi kommentdagi xatodan ham xabar topadi


def test_old_comment_is_not_retried(setup):
    a, ai, db = setup["agent"], setup["ai"], setup["db"]

    async def scenario():
        restore = break_ai(ai)
        await a.handle_webhook(comment_event(BOOKS_IG, "k1", "u1", "ali", "narxi?"))
        restore()
        a.reset_ai_backoff()
        db._exec("UPDATE comments SET created_at=?", (iso(now() - timedelta(days=2)),))
        assert await a.retry_comments() == 0

    run(scenario())


# ===================== AI klienti: xizmat ishlamayaptimi yoki bitta so'rov xatomi =====================
def ai_with(status, body):
    import anthropic
    ai = AI("k", "claude-haiku-5-5")
    ai.client = anthropic.AsyncAnthropic(api_key="k", max_retries=0, http_client=httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda r: httpx2.Response(status, json=body))))
    return ai


@pytest.mark.parametrize("status,message,unavailable", [
    (403, "INSUFFICIENT_BALANCE", True), (529, "overloaded", True), (401, "bad key", True), (429, "slow down", True),
    (400, "Your credit balance is too low", True), (400, "image is invalid", False), (413, "too large", False)])
def test_ai_error_classification(status, message, unavailable):
    ai = ai_with(status, {"type": "error", "error": {"type": "x", "message": message}})
    assert run(ai.dm_reply("k", "r", [{"role": "user", "content": "salom"}])) is None
    assert ai.unavailable is unavailable and bool(ai.problem) is unavailable


# ===================== Telegram ishlamay qolganda =====================
def test_operator_alert_is_delivered_after_telegram_recovers(setup):
    a, ai, db, tg = setup["agent"], setup["ai"], setup["db"], setup["tg"]
    orig = tg.send

    async def down(*_, **__):
        return None

    async def scenario():
        tg.send = down
        ai.dm_queue.append(dm("Operator bog'lanadi", needs_human=True, handoff_reason="shikoyat"))
        await write(setup, "h1", "kitob yirtiq keldi", "m1")
        tg.send = orig
        assert await a.flush_outbox() == 1
        assert await a.flush_outbox() == 0

    run(scenario())
    assert sum("OPERATOR KERAK" in t for t in tg.texts()) == 1
    assert tg.buttons[-1][0][1][1] == f"ho:ai:{conv_key(setup['books'], 'h1')}"


def test_unconfigured_telegram_is_not_called_for_old_leads(setup):
    a, db, tg = setup["agent"], setup["db"], setup["tg"]
    c = db.ensure_conv(setup["books"], "x")
    db.add_lead(setup["books"], c["id"], "+998901234567", {}, "dm", tg_sent=False)
    tg.ready = lambda chat=None: False
    assert run(a.retry_unsent_leads()) == 0 and tg.sent == []
    assert len(db.unsent_leads()) == 1


def test_lead_of_disabled_profile_does_not_block_queue(setup):
    a, db, tg = setup["agent"], setup["db"], setup["tg"]
    c = db.ensure_conv(setup["books"], "x")
    db.add_lead(setup["books"], c["id"], "+998901234567", {}, "dm", tg_sent=False)
    db.update_account(setup["books"], active=0)
    a.reload()
    assert run(a.retry_unsent_leads()) == 1 and db.unsent_leads() == []


def test_telegram_log_has_no_customer_data(caplog):
    tg = Telegram("", "")
    for _ in range(3):
        assert run(tg.send("LEAD +998901234567")) is None
    assert "998901234567" not in caplog.text
    assert caplog.text.count("Telegram sozlanmagan") == 1


def test_reply_works_after_main_group_migrates(setup):
    """Asosiy guruh supergroup'ga aylangach savollar yangi ID bilan saqlanadi — Reply topiladi."""
    a, db, tg = setup["agent"], setup["db"], setup["tg"]
    tg.migrations["-100main"] = "-100new"
    run(a.ask_owner(a.profiles[setup["books"]], "Ish vaqti?", None, None))
    assert db.list_gaps()[0]["tg_chat_id"] == "-100new"


# ===================== Telegram xavfsizligi =====================
def test_group_bind_code_is_single_use(setup):
    a, db, tg = setup["agent"], setup["db"], setup["tg"]
    db.kv_set("tg_bind:bind_abc", str(setup["books"]))
    upd = lambda chat: {"message": {"message_id": 1, "text": "/start bind_abc", "chat": {"id": chat}, "from": {"id": 5}}}
    run(a.handle_telegram_update(upd(-1001), set()))
    run(a.handle_telegram_update(upd(-1002), set()))  # guruhdagi begona odam kodni boshqa guruhda ishlatmoqchi
    assert db.get_account(setup["books"])["tg_chat_id"] == "-1001"


def test_commands_ignored_in_unknown_chat(setup):
    a, tg = setup["agent"], setup["tg"]
    cmd = {"message": {"message_id": 2, "text": "/holat", "chat": {"id": 777}, "from": {"id": 777}}}
    run(a.handle_telegram_update(cmd, set()))
    assert tg.sent == []
    run(a.handle_telegram_update(cmd, {"777"}))  # ro'yxatdagi admin shaxsiy chatda so'rashi mumkin
    assert len(tg.sent) == 1


# ===================== Parallel yuborish =====================
def test_comment_and_dm_to_same_customer_at_once(setup):
    a, ai, ig = setup["agent"], setup["ai"], setup["ig_books"]

    async def slow(rid, text, on_sent=None):
        await asyncio.sleep(0.05)
        return ["m"]

    ig.send_dm = slow

    async def scenario():
        ai.comment_queue.append(cm("SAVOL", "ok", "Salom"))
        return await asyncio.gather(a.send_dm(a.profiles[setup["books"]], "u1", "javob"),
                                    a.handle_webhook(comment_event(BOOKS_IG, "c1", "u1", "x", "narxi?")))

    assert run(scenario())[0] == ["m"]
    assert a._sending == {}


# ===================== Instagram =====================
def test_post_caption_error_is_not_cached():
    ig, n = Instagram("t", "1"), []

    async def get(path, params=None):
        n.append(path)
        if len(n) == 1:
            raise IGError(0, "tarmoq", path)
        return {"caption": "narxi 5000"}

    ig._get = get

    async def scenario():
        assert await ig.get_media("m") == {}
        return await ig.get_media("m")

    assert run(scenario())["caption"] == "narxi 5000"


def history_ig(ig, items):
    async def conversations(limit=50, pages=4):
        return [{"id": "t", "participants": {"data": [{"id": BOOKS_IG}, {"id": "z"}]}}]

    async def conversation_messages(cid, limit=50):
        return items

    ig.conversations, ig.conversation_messages = conversations, conversation_messages


def test_imported_history_keeps_chronological_order(setup):
    a, db = setup["agent"], setup["db"]
    c = db.ensure_conv(setup["books"], "z")
    db.add_message(c["id"], "user", "YANGI savol")
    history_ig(setup["ig_books"], [{"id": "old", "created_time": "2026-01-01T10:00:00+0000", "from": {"id": BOOKS_IG}, "message": "ESKI"}])
    run(a.import_history(a.profiles[setup["books"]], analyze=False))
    assert [m["text"] for m in db.history(c["id"])] == ["ESKI", "YANGI savol"]
    assert db.last_message_role(c["id"]) == "user"
    assert db.list_convs()[0]["last_text"] == "YANGI savol"


def test_import_skips_messages_already_saved_under_other_mid(setup):
    """Facebook login'da bizning xabarlar mid'i boshqacha qaytadi — ikki marta yozilmasin."""
    a, db = setup["agent"], setup["db"]
    c = db.ensure_conv(setup["books"], "z")
    db.add_message(c["id"], "assistant", "Narxi 269 000 so'm", mid="mid-A")
    stamp = now().strftime("%Y-%m-%dT%H:%M:%S+0000")
    history_ig(setup["ig_books"], [{"id": "mid-B", "created_time": stamp, "from": {"id": BOOKS_IG}, "message": "Narxi 269 000 so'm"}])
    run(a.import_history(a.profiles[setup["books"]], analyze=False))
    assert len(db.history(c["id"])) == 1


# ===================== Katalog =====================
def test_csv_without_column_keeps_owner_fields():
    db = DB(":memory:")
    db.upsert_product(name="Saodat", category="Kitoblar", price=1, template="SHABLON", post_ids=["p1"], in_stock=0)
    catalog.import_csv(db, "nomi,kategoriya,narx\nSaodat,Kitoblar,5000\n")
    p = db.list_products()[0]
    assert (p["price"], p["template"], p["post_ids"], p["in_stock"]) == (5000, "SHABLON", ["p1"], 0)


def test_csv_with_empty_cell_clears_field():
    db = DB(":memory:")
    db.upsert_product(name="Saodat", category="Kitoblar", price=1, template="SHABLON")
    catalog.import_csv(db, "nomi,kategoriya,narx,shablon\nSaodat,Kitoblar,5000,\n")
    assert db.list_products()[0]["template"] == ""


SHOP = "https://shop.uz"


class StatusFetcher(FakeFetcher):
    def __init__(self, pages, statuses=None):
        super().__init__(pages)
        self.statuses = statuses or {}

    async def _get(self, url):
        return (self.statuses[url], "") if url in self.statuses else await super()._get(url)


def shop():
    db = DB(":memory:")
    pages = {SHOP: HOME_HTML, SHOP + "/product/1": PRODUCT_HTML, SHOP + "/product/2": PRODUCT_HTML.replace("Saodat asri", "Ikkinchi")}
    run(scraper.import_site(db, SHOP, fetcher=StatusFetcher(pages)))
    assert [p["in_stock"] for p in db.list_products()] == [1, 1]
    return db, pages


def test_single_page_import_keeps_other_products_in_stock():
    db, pages = shop()
    run(scraper.import_site(db, SHOP + "/product/1", fetcher=StatusFetcher(pages)))
    assert [p["in_stock"] for p in db.list_products()] == [1, 1]


@pytest.mark.parametrize("status", [503, 403])
def test_site_error_does_not_mark_out_of_stock(status):
    db, pages = shop()
    rep = run(scraper.import_site(db, SHOP, fetcher=StatusFetcher(pages, {SHOP + "/product/2": status})))
    assert [p["in_stock"] for p in db.list_products()] == [1, 1] and rep.errors


def test_product_limit_does_not_mark_rest_out_of_stock():
    db, pages = shop()
    run(scraper.import_site(db, SHOP, max_products=1, fetcher=StatusFetcher(pages)))
    assert [p["in_stock"] for p in db.list_products()] == [1, 1]


def test_ai_outage_does_not_mark_out_of_stock():
    db = DB(":memory:")
    url = SHOP + "/product/1"
    db.upsert_scraped(url, "Noyob", "Umumiy", 1000, None, "", "", "sayt:shop.uz")

    class DownAI:
        unavailable = True

        async def extract_product(self, text, url):
            return None

    pages = {SHOP: HOME_HTML, url: "<html><body>notanish tuzilish</body></html>"}
    run(scraper.import_site(db, SHOP, ai=DownAI(), fetcher=StatusFetcher(pages)))
    assert db.list_products()[0]["in_stock"] == 1


# ===================== Baza =====================
def test_old_database_is_upgraded(tmp_path):
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.executescript("CREATE TABLE conversations (id TEXT PRIMARY KEY, account_id INTEGER, updated_at TEXT);"
                      "CREATE TABLE comments (id TEXT PRIMARY KEY, account_id INTEGER, category TEXT, created_at TEXT);"
                      "INSERT INTO conversations(id, account_id) VALUES ('1:a', 1);")
    old.commit()
    old.close()
    db = DB(path)
    row = db._one("SELECT reply_due, reply_tries FROM conversations")
    assert row == {"reply_due": None, "reply_tries": 0}  # eski dialoglarga ommaviy javob ketmaydi
    assert db._all("SELECT tries FROM comments") == []


# ===================== Fon vazifalari =====================
def test_failing_or_slow_job_does_not_stop_others():
    from app.jobs import Job, run_job
    ran = []

    async def bad():
        ran.append("bad")
        raise RuntimeError("katalog havolasi ishlamaydi")

    async def slow():
        await asyncio.sleep(10)

    async def good():
        ran.append("good")

    async def scenario():
        tasks = [asyncio.create_task(run_job(Job(n, 0.01, f))) for n, f in (("bad", bad), ("slow", slow), ("good", good))]
        await asyncio.sleep(0.08)
        for t in tasks:
            t.cancel()

    run(scenario())
    assert ran.count("good") >= 3 and ran.count("bad") >= 3


# ===================== Panel =====================
@pytest.fixture
def panel():
    from fastapi.testclient import TestClient
    import app.main as main
    main.env.admin_password = "parol"
    main.login_guard.clear()
    yield main, TestClient(main.app), ("admin", "parol")
    main.login_guard.clear()


def test_panel_shows_claude_problem(panel, monkeypatch):
    main, client, auth = panel
    ai = AI("k", "claude-haiku-5-5")
    ai.problem = "Claude API xato 403: INSUFFICIENT_BALANCE"
    monkeypatch.setattr(main.agent, "ai", ai)
    assert "INSUFFICIENT_BALANCE" in client.get("/dialoglar", auth=auth).text
    assert client.get("/health").json()["ai_ok"] is False
    ai.problem = ""
    assert client.get("/health").json()["ai_ok"] is True


def test_login_is_throttled(panel):
    main, client, _ = panel
    for _ in range(main.LOGIN_MAX_FAILS):
        client.post("/kirish", data={"parol": "xato"}, follow_redirects=False)
    r = client.post("/kirish", data={"parol": "parol"}, follow_redirects=False)
    assert "set-cookie" not in r.headers
    assert client.get("/", auth=("a", "parol"), follow_redirects=False).status_code == 303


def test_session_cookie_is_secure_on_https(panel):
    from fastapi.testclient import TestClient
    main, client, _ = panel
    https = TestClient(main.app, base_url="https://testserver")
    assert "secure" in https.post("/kirish", data={"parol": "parol"}, follow_redirects=False).headers["set-cookie"].lower()
    assert "secure" not in client.post("/kirish", data={"parol": "parol"}, follow_redirects=False).headers["set-cookie"].lower()


def test_duplicate_product_name_shows_error(panel):
    main, client, auth = panel
    main.db.upsert_product(name="Bir", category="Sinov", price=1)
    pid = main.db.upsert_product(name="Ikki", category="Sinov", price=1)
    r = client.post(f"/mahsulot/{pid}", data={"name": "Bir", "category": "Sinov"}, auth=auth, follow_redirects=False)
    assert r.status_code == 303 and "xato=" in r.headers["location"]


def test_attacker_does_not_lock_out_owner_behind_cloudflare(panel):
    """Server Cloudflare va nginx ortida: hamma so'rov bitta manzildan keladi, haqiqiy IP sarlavhada."""
    main, client, _ = panel
    post = lambda ip, parol: client.post("/kirish", data={"parol": parol}, headers={"cf-connecting-ip": ip}, follow_redirects=False)
    for _ in range(main.LOGIN_MAX_FAILS):
        post("203.0.113.9", "xato")
    assert "set-cookie" not in post("203.0.113.9", "parol").headers
    assert "set-cookie" in post("198.51.100.7", "parol").headers


def test_no_throttle_when_visitor_ip_is_unknown(panel):
    """Proksi haqiqiy IP'ni bermasa, hamma bitta manzil bo'lib ko'rinadi — bloklash egasini ham to'sardi."""
    from fastapi.testclient import TestClient
    main, _, _ = panel
    client = TestClient(main.app, client=("127.0.0.1", 5000))
    for _ in range(main.LOGIN_MAX_FAILS + 1):
        client.post("/kirish", data={"parol": "xato"}, follow_redirects=False)
    assert "set-cookie" in client.post("/kirish", data={"parol": "parol"}, follow_redirects=False).headers


def test_session_cookie_is_secure_behind_https_proxy(panel, monkeypatch):
    main, client, _ = panel
    cookie = lambda **h: client.post("/kirish", data={"parol": "parol"}, headers=h, follow_redirects=False).headers["set-cookie"].lower()
    assert "secure" in cookie(**{"x-forwarded-proto": "https"})
    monkeypatch.setattr(main.env, "public_url", "https://testserver")
    assert "secure" in cookie()


def test_gaps_page_shows_error(panel):
    _, client, auth = panel
    assert "Guruh ulanmagan" in client.get("/savollar", params={"xato": "Guruh ulanmagan"}, auth=auth).text


def test_blank_number_setting_keeps_old_value(panel):
    main, client, auth = panel
    acc = main.db.save_account(name="Sinov", ig_id="999", ig_username="sinov", ig_token="t") if hasattr(main.db, "save_account") \
        else main.db.add_account(name="Sinov", ig_id="999", ig_username="sinov", ig_token="t")
    client.post(f"/profil/{acc}/sozlamalar", data={"agent.max_javoblar": "7"}, auth=auth, follow_redirects=False)
    client.post(f"/profil/{acc}/sozlamalar", data={"agent.max_javoblar": ""}, auth=auth, follow_redirects=False)
    assert "max_javoblar: 7" in main.db.get_account(acc)["settings_yaml"]


# ===================== Ikki marta yubormaslik =====================
def test_message_during_recovery_gets_one_reply(setup):
    a, ai, db, ig = setup["agent"], setup["ai"], setup["db"], setup["ig_books"]

    async def scenario():
        restore = break_ai(ai)
        await write(setup, "c1", "narxi?", "m1")
        restore()
        a.reset_ai_backoff()
        age_due(db)
        ai.dm_queue += [dm("269 000 so'm"), dm("IKKINCHI")]
        lock = a._locks[conv_key(setup["books"], "c1")]
        await lock.acquire()  # shu dialogda boshqa ish ketyapti (masalan egasining javobi)
        retry = asyncio.create_task(a.retry_replies())
        await asyncio.sleep(0)
        await a.handle_webhook(msg_event(BOOKS_IG, "c1", "bormi?", "m2"))
        await asyncio.sleep(0.03)
        lock.release()
        await retry
        await a.flush()

    run(scenario())
    assert len(ig.dms) == 1


def test_same_dm_delivered_twice_at_once(setup):
    a, ai, db, ig = setup["agent"], setup["ai"], setup["db"], setup["ig_books"]

    async def slow_user(igsid):
        await asyncio.sleep(0.02)
        return {"username": "ali"}

    ig.get_user = slow_user

    async def scenario():
        ai.dm_queue += [dm("Salom"), dm("Salom")]
        ev = msg_event(BOOKS_IG, "c1", "salom", "m1")
        await asyncio.gather(a.handle_webhook(ev), a.handle_webhook(ev))
        await a.flush()

    run(scenario())
    assert len(db.history(conv_key(setup["books"], "c1"))) == 2  # mijoz xabari + bitta javob
