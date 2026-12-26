"""Shoxmarket: mahsulot → oqim, lidni yuborish qoidalari, «tugagan» belgisi."""
import asyncio
from urllib.parse import parse_qs

import httpx
import pytest

from app import telegram as tgfmt
from app.market import Market, offer_id, problem, stream_key, stream_url
from tests.test_flow import BOOKS_IG, _cb, dm, msg_event, run, setup  # noqa: F401
from tests.test_panel import two  # noqa: F401

SHOP = "https://shoxmarket.uz/product/"


class Server:
    """Soxta Shoxmarket: sayt sahifalari va /create."""
    def __init__(self):
        self.orders, self.gone, self.reply = [], set(), lambda: httpx.Response(200, json={"ok": True, "id": 777})

    def __call__(self, request):
        if request.url.path == "/create":
            self.orders.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
            return self.reply()
        return httpx.Response(404 if str(request.url) in self.gone else 200, text="<html>")


@pytest.fixture
def shox(setup):  # noqa: F811
    db, server = setup["db"], Server()
    market = Market(db, api_key=lambda key: "kalit", http=httpx.AsyncClient(transport=httpx.MockTransport(server)))
    db.set_offer(setup["saodat"], "27")
    db.update_product(setup["saodat"], stream="oqim-saodat")
    quron = db.upsert_product(name="Tajvidli Qur'on", category="Kitoblar", price=95000, source_url=SHOP + "18",
                              source="sayt:shoxmarket.uz", stream="oqim-quron")
    setup["agent"].market = market
    noaniq = db.upsert_product(name="Oqimsiz kitob", category="Kitoblar", price=1000, source_url=SHOP + "99", source="sayt:shoxmarket.uz")
    return {**setup, "server": server, "agent_market": market, "quron": quron, "oqimsiz": noaniq}


def lead(s, product_id=None, mid="m1", who="ali"):
    async def go():
        s["ai"].dm_queue.append(dm("Rahmat!", product_id=product_id, name="Ali", interest="kitob"))
        await s["agent"].handle_webhook(msg_event(BOOKS_IG, who, "olaman 90 123 45 67", mid))
        await s["agent"].flush()
    run(go())
    return s["db"].list_leads()[0]["id"]


def send(s, lead_id, product_id, force=False):
    row = s["db"].get_lead(lead_id)
    return run(s["agent_market"].send(row, s["db"].get_product(product_id, row["account_id"]), "Ali", row["phone"], "Admin", force=force))


def test_offer_number_comes_from_site_address():
    assert offer_id({"source_url": SHOP + "15"}) == "15" and offer_id({"source_url": "https://www.shoxmarket.uz/product/7/"}) == "7"
    for bad in (None, "", "https://boshqa.uz/product/15", "https://shoxmarket.uz.evil.uz/product/1"):
        assert offer_id({"source_url": bad}) is None


def test_lead_goes_to_products_own_stream_once(shox):
    n = lead(shox, shox["saodat"])
    assert shox["server"].orders == []  # lidning o'zi Shoxmarket'ga hech narsa yubormaydi
    assert send(shox, n, shox["saodat"]).market_id == "777"
    o = shox["server"].orders[0]
    assert (o["api_key"], o["stream"], o["offer_id"], o["name"], o["phone"]) == ("kalit", "oqim-saodat", "27", "Ali", "+998901234567")
    assert send(shox, n, shox["saodat"]).status == "takror" and len(shox["server"].orders) == 1
    send(shox, n, shox["quron"])
    assert [o["offer_id"] for o in shox["server"].orders] == ["27", "18"]


def test_two_quick_sends_make_one_order(shox):
    row = shox["db"].get_lead(lead(shox, shox["saodat"]))
    go = lambda: shox["agent_market"].send(row, shox["db"].get_product(shox["saodat"]), "Ali", row["phone"], "Admin")  # noqa: E731

    async def both():
        await asyncio.gather(go(), go())
    run(both())
    assert len(shox["server"].orders) == 1


def test_missing_stream_blocks_sending(shox):
    res = send(shox, lead(shox, shox["oqimsiz"]), shox["oqimsiz"])
    assert shox["server"].orders == [] and "oqim kiritilmagan" in res.message


def test_rejection_reason_is_shown_and_can_be_retried(shox):
    n = lead(shox, shox["saodat"])
    shox["server"].reply = lambda: httpx.Response(200, json={"ok": False, "message": "Offer faol emas"})
    assert send(shox, n, shox["saodat"]).message == "Offer faol emas"
    shox["server"].reply = lambda: httpx.Response(200, json={"success": True, "id": 5})
    assert send(shox, n, shox["saodat"]).market_id == "5" and len(shox["server"].orders) == 2


def test_no_answer_is_not_resent_by_accident(shox):
    """Javob kelmasa lid yetgan bo'lishi mumkin: oddiy yuborish takrorlamaydi, ataylab qayta yuborish kerak."""
    n = lead(shox, shox["saodat"])

    def boom():
        raise httpx.ReadTimeout("kutish tugadi")
    shox["server"].reply = boom
    assert send(shox, n, shox["saodat"]).status == "noaniq"
    assert send(shox, n, shox["saodat"]).status == "takror" and len(shox["server"].orders) == 1
    shox["server"].reply = lambda: httpx.Response(200, json={"ok": True, "id": 9})
    assert send(shox, n, shox["saodat"], force=True).market_id == "9" and len(shox["server"].orders) == 2


def test_product_removed_from_site_is_not_sent(shox):
    n = lead(shox, shox["saodat"])
    shox["server"].gone.add(SHOP + "27")
    assert send(shox, n, shox["saodat"]).status == "xato"
    assert shox["server"].orders == [] and not shox["db"].get_product(shox["saodat"])["in_stock"]


def test_sold_out_mark_stops_ai_and_survives_site_sync(shox):
    a, db, pid = shox["agent"], shox["db"], shox["saodat"]
    db.update_product(pid, in_stock=0)
    sync = lambda: db.upsert_scraped(source_url=SHOP + "27", name="x", category="Kitoblar", price=270000, old_price=None,  # noqa: E731
                                     description="", image_url="", source="sayt:shoxmarket.uz")
    sync()
    assert not db.get_product(pid)["in_stock"] and db.get_product(pid)["price"] == 270000
    line = next(x for x in a.knowledge(a.profiles[shox["books"]]).splitlines() if "Saodat asri" in x)
    assert "HOZIR MAVJUD EMAS" in line
    db.update_product(pid, in_stock=1)  # panelda qaytarildi
    sync()
    assert db.get_product(pid)["in_stock"]


def test_product_back_on_site_returns_to_sale(shox):
    db, pid = shox["db"], shox["saodat"]
    db.mark_missing_scraped("sayt:shoxmarket.uz", set())
    assert not db.get_product(pid)["in_stock"]
    db.update_product(pid, in_stock=0, name="Saodat asri")  # shakl shunchaki saqlandi — qo'lda «tugagan» deb hisoblanmaydi
    db.upsert_scraped(source_url=SHOP + "27", name="x", category="Kitoblar", price=1, old_price=None, description="", image_url="", source="sayt:shoxmarket.uz")
    assert db.get_product(pid)["in_stock"]


def test_linking_own_product_absorbs_imported_copy(setup):  # noqa: F811
    db, pid = setup["db"], setup["saodat"]
    copy = db.upsert_product(name="Saodat asri to'plam", category="Kitoblar", price=269000, source_url=SHOP + "27",
                             source="sayt:shoxmarket.uz", stream="s1", image_url="https://x/i.jpg")
    db.add_memory("savol", "javob", None, copy, "panel")
    db.set_offer(pid, "27")
    p = db.get_product(pid)
    assert db.get_product(copy) is None and p["source_url"] == SHOP + "27" and p["stream"] == "s1" and p["template"]
    assert db.list_memory()[0]["product_id"] == pid
    db.set_offer(pid, "")
    assert not db.get_product(pid)["source_url"]


def test_panel_streams_page_saves_numbers_and_streams(two):  # noqa: F811
    main, client, _ = two
    a = main.db.upsert_product(name="Oqim sinovi", category="Kitoblar", price=1)
    page = client.get("/oqimlar").text
    assert "Oqim sinovi" in page and f'name="oqim_{a}"' in page
    client.post("/oqimlar", data={f"raqam_{a}": "15", f"oqim_{a}": " abc123 "})
    p = main.db.get_product(a)
    assert offer_id(p) == "15" and p["stream"] == "abc123"
    r = client.post("/oqimlar", data={f"raqam_{a}": "o'n besh", f"oqim_{a}": "abc123"})
    assert "raqam" in r.text.lower() and offer_id(main.db.get_product(a)) == "15"
    main.db.delete_product(a)


def test_panel_never_shows_market_key(two):  # noqa: F811
    main, client, _ = two
    client.post("/ulanishlar", data={"shox_api_key": "juda-maxfiy-kalit-12345"})
    assert main.market.api_key("shox") and "juda-maxfiy-kalit-12345" not in client.get("/ulanishlar").text
    main.env.shox_api_key = ""
    main.db.kv_set("cfg:shox_api_key", "")


def test_later_interest_does_not_replace_ordered_product(shox):
    n = lead(shox, shox["saodat"])

    async def go():
        shox["ai"].dm_queue.append(dm("xo'p", product_id=shox["quron"]))
        await shox["agent"].handle_webhook(msg_event(BOOKS_IG, "ali", "qur'on ham bormi", "m2"))
        await shox["agent"].flush()
    run(go())
    assert shox["db"].get_lead(n)["data"]["product_id"] == shox["saodat"]


def test_same_number_never_deletes_hand_made_product(setup):  # noqa: F811
    db = setup["db"]
    db.set_offer(setup["saodat"], "27")  # shabloni bor — qo'lda sozlangan
    with pytest.raises(ValueError):
        db.set_offer(setup["grusha"], "27")
    assert db.get_product(setup["saodat"])["template"]


def test_connection_failure_can_be_retried(shox):
    n = lead(shox, shox["saodat"])

    def down():
        raise httpx.ConnectError("ulanmadi")
    shox["server"].reply = down
    assert send(shox, n, shox["saodat"]).status == "xato"
    shox["server"].reply = lambda: httpx.Response(200, json={"ok": True, "id": 3})
    assert send(shox, n, shox["saodat"]).market_id == "3"


def test_maintenance_page_does_not_mark_everything_sold_out(setup, monkeypatch):  # noqa: F811
    """Sayt «texnik ishlar» sahifasini 200 bilan qaytarsa, mahsulotlar sotuvdan tushib qolmasin."""
    from app import scraper
    db = setup["db"]
    ids = [db.upsert_product(name=f"M{i}", category="Kitoblar", price=1, source_url=f"{SHOP}{i}", source="sayt:shoxmarket.uz") for i in range(1, 5)]

    async def found(fetcher, start, limit, known):
        return sorted(known), True
    monkeypatch.setattr(scraper, "discover", found)

    class Site:
        async def get(self, url):
            return 200, "<html><body>Texnik ishlar olib borilmoqda</body></html>"
    report = run(scraper.import_site(db, "https://shoxmarket.uz/", fetcher=Site()))
    assert all(db.get_product(i)["in_stock"] for i in ids) and report.errors


# ===================== Lidni tugma bilan yuborish =====================
LINK = "https://shoxmarket.uz/link/38nGqrIx"


@pytest.fixture
def ready(shox, monkeypatch):
    monkeypatch.setattr(tgfmt, "PANEL_URL", "https://panel.uz")
    shox["db"].update_product(shox["saodat"], stream=LINK)
    return shox


def press(s, data, user=5):
    run(s["agent"].handle_telegram_update(_cb(data, user=user), admin_ids=set()))
    return s["tg"].toasts[-1]


def shown(s):
    edits = getattr(s["tg"], "edits", [])
    return (edits[-1][2], s["tg"].edit_buttons[-1]) if edits else (s["tg"].sent[0][1], s["tg"].buttons[0])


def flat(buttons):
    return [b for row in buttons or [] for b in row]


def test_stream_may_be_written_as_link_or_key():
    shop = {"name": "K", "source_url": SHOP + "12"}
    assert stream_key(LINK) == stream_key(f" {LINK}/?a=1 ") == stream_key("38nGqrIx") == "38nGqrIx" and stream_key(None) == ""
    assert stream_url({**shop, "stream": LINK}) == stream_url({**shop, "stream": "38nGqrIx"}) == LINK
    assert stream_url({**shop, "stream": ""}) is None and stream_url({"stream": LINK}) is None and stream_url(None) is None
    assert "boshqa sayt" in problem({**shop, "stream": "https://went.uz/link/abc"}) and problem({**shop, "stream": LINK}) is None


def test_card_shows_stream_link_with_preview_and_send_button(ready):
    n = lead(ready, ready["saodat"])
    text, buttons = shown(ready)
    assert text.splitlines()[0] == LINK and ready["tg"].previews[0] == LINK
    assert buttons == [[("Shoxmarket'ga yuborish", f"yubor:{n}")],
                       [("Tekshirib yuborish", f"https://panel.uz/dialog/{ready['books']}%3Aali?yubor=1"), ("Qo'lda kiritdim", f"cpa:{n}")]]


def test_profiles_own_stream_is_in_card_and_order(ready):
    ready["db"].set_account_products(ready["books"], set(), set(), {ready["saodat"]: "ozimniki"})
    n = lead(ready, ready["saodat"])
    assert shown(ready)[0].startswith("https://shoxmarket.uz/link/ozimniki\n")
    press(ready, f"yubor:{n}")
    assert ready["server"].orders[0]["stream"] == "ozimniki"


def test_card_without_ready_product_offers_choosing_stream(ready):
    n = lead(ready, ready["oqimsiz"])
    text, buttons = shown(ready)
    assert text.startswith(SHOP + "99\n")
    assert buttons == [[("Oqim tanlab yuborish", f"https://panel.uz/dialog/{ready['books']}%3Aali?yubor=1")], [("CPA saytga yubordim", f"cpa:{n}")]]


def test_press_sends_order_once_and_closes_card(ready):
    n = lead(ready, ready["saodat"])
    assert "yuborildi" in press(ready, f"yubor:{n}") and "777" in ready["tg"].toasts[-1]
    order = ready["server"].orders[0]
    assert (order["stream"], order["offer_id"], order["name"], order["phone"]) == ("38nGqrIx", "27", "Ali", "+998901234567")
    text, buttons = shown(ready)
    assert text.endswith("SHOXMARKET'GA YUBORILDI. Buyurtma raqami: 777") and not buttons
    assert "avval" in press(ready, f"yubor:{n}", user=6).lower() and len(ready["server"].orders) == 1
    assert ready["db"].get_lead(n)["cpa_by"] == "Ali"


def test_rejected_order_keeps_buttons_and_shows_reason(ready):
    n = lead(ready, ready["saodat"])
    ready["server"].reply = lambda: httpx.Response(200, json={"success": False, "msg": "stream noto'g'ri!"})
    assert "stream noto" in press(ready, f"yubor:{n}") and ready["tg"].alerts[-1]
    text, buttons = shown(ready)
    assert "YUBORILMADI: stream noto" in text and (("Shoxmarket'ga yuborish", f"yubor:{n}") in flat(buttons))
    assert not ready["db"].get_lead(n)["cpa_at"]
    ready["server"].reply = lambda: httpx.Response(200, json={"success": True, "data": {"order_id": 88}})
    press(ready, f"yubor:{n}")
    assert shown(ready)[0].endswith("Buyurtma raqami: 88") and "YUBORILMADI" not in shown(ready)[0]


def test_no_answer_asks_to_check_before_resending(ready):
    n = lead(ready, ready["saodat"])

    def silent():
        raise httpx.ReadTimeout("javob yo'q")
    ready["server"].reply = silent
    press(ready, f"yubor:{n}")
    text, buttons = shown(ready)
    assert "javob bermadi" in text and ("Qayta yuborish", f"yubor:{n}:q") in flat(buttons)
    press(ready, f"yubor:{n}")  # eski tugma: tekshirmasdan ikkinchi marta ketmaydi
    assert len(ready["server"].orders) == 1
    ready["server"].reply = lambda: httpx.Response(200, json={"ok": True, "id": 9})
    press(ready, f"yubor:{n}:q")
    assert len(ready["server"].orders) == 2 and ready["db"].get_lead(n)["cpa_at"]


def test_missing_key_is_explained(ready):
    n = lead(ready, ready["saodat"])
    ready["agent_market"].api_key = lambda key: ""
    assert "kaliti" in press(ready, f"yubor:{n}") and ready["tg"].alerts[-1]
    assert not ready["server"].orders and not ready["db"].get_lead(n)["cpa_at"]


def test_operator_checks_and_corrects_before_sending(ready):
    """Paneldan: boshqa mahsulot, to'g'ri ism va raqam. Tuzatish lidda ham qoladi."""
    n = lead(ready)
    r = run(ready["agent"].send_to_cpa(n, "Panel", product_id=ready["quron"], name="Vali Aliyev", phone="+998911112233"))
    assert r.status == "yuborildi"
    order, row = ready["server"].orders[0], ready["db"].get_lead(n)
    assert (order["offer_id"], order["name"], order["phone"]) == ("18", "Vali Aliyev", "+998911112233")
    assert (row["phone"], row["cpa_phone"], row["data"]["name"], row["data"]["product_id"]) == ("+998911112233", "+998911112233", "Vali Aliyev", ready["quron"])
    assert "Tajvidli" in shown(ready)[0] and "+998911112233" in shown(ready)[0]
    # shu mijozga yana bir mahsulot: ikkinchi buyurtma ketadi, lidning o'z mahsuloti o'zgarmaydi
    assert run(ready["agent"].send_to_cpa(n, "Panel", product_id=ready["saodat"], phone="+998911112233")).status == "yuborildi"
    assert ready["db"].get_lead(n)["data"]["product_id"] == ready["quron"] and len(ready["server"].orders) == 2


def test_panel_chat_sends_checked_lead(two, monkeypatch):  # noqa: F811
    main, client, (a, _) = two
    server, db = Server(), main.db
    monkeypatch.setattr(main.market, "http", httpx.AsyncClient(transport=httpx.MockTransport(server)))
    monkeypatch.setattr(main.env, "shox_api_key", "maxfiy-k")
    pid = db.upsert_product(name="Ortopedik Joynamoz", category="Dekor", price=1000, source_url=SHOP + "7712", source="sayt:shoxmarket.uz", stream=LINK)
    conv = db.ensure_conv(a, "kitob-mijoz")["id"]
    url = f"/dialog/{conv}"
    assert "data-cpa-open" not in client.get(url).text  # raqam yo'q — yuboradigan narsa yo'q
    n = db.add_lead(a, conv, "+998901112233", {"product_id": pid, "name": "Malika"}, "dm")
    page = client.get(url).text
    assert "data-cpa-open" in page and "Shoxmarket'ga yuborish" in page and LINK in page and "maxfiy-k" not in page
    form = {"lid": n, "mahsulot": pid, "ism": "Malika", "telefon": "raqam emas"}
    assert "raqam" in client.post(f"{url}/cpa", data=form).text.lower() and not server.orders
    assert "yuborildi" in client.post(f"{url}/cpa", data={**form, "telefon": "90 111 22 33"}).text
    assert server.orders[0]["stream"] == "38nGqrIx" and "777" in client.get(url).text
    other = db.ensure_conv(a, "boshqa")["id"]  # begona suhbat manzili orqali yuborib bo'lmaydi
    assert client.post(f"/dialog/{other}/cpa", data=form).status_code == 404
    db._exec("DELETE FROM products WHERE id=?", (pid,)); db._exec("DELETE FROM leads WHERE id=?", (n,)); db._exec("DELETE FROM market_orders WHERE lead_id=?", (n,))
