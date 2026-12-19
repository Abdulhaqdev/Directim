"""Shoxmarket: mahsulot → oqim, lidni Telegram tugmasi bilan yuborish, «tugagan» belgisi."""
import asyncio
from urllib.parse import parse_qs

import httpx
import pytest

from app.market import Market, offer_id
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
    a, db, server = setup["agent"], setup["db"], Server()
    a.market = Market(db, api_key=lambda: "kalit", endpoint="https://api.shoxmarket.uz/create",
                      http=httpx.AsyncClient(transport=httpx.MockTransport(server)))
    db.set_offer(setup["saodat"], "27")
    db.update_product(setup["saodat"], stream="oqim-saodat")
    quron = db.upsert_product(name="Tajvidli Qur'on", category="Kitoblar", price=95000, source_url=SHOP + "18",
                              source="sayt:shoxmarket.uz", stream="oqim-quron")
    noaniq = db.upsert_product(name="Oqimsiz kitob", category="Kitoblar", price=1000, source_url=SHOP + "99", source="sayt:shoxmarket.uz")
    return {**setup, "server": server, "quron": quron, "oqimsiz": noaniq}


def lead(s, product_id=None, mid="m1", who="ali"):
    async def go():
        s["ai"].dm_queue.append(dm("Rahmat!", product_id=product_id, name="Ali", interest="kitob"))
        await s["agent"].handle_webhook(msg_event(BOOKS_IG, who, "olaman 90 123 45 67", mid))
        await s["agent"].flush()
    run(go())
    return s["db"].list_leads()[0]["id"]


def press(s, data):
    run(s["agent"].handle_telegram_update(_cb(data), admin_ids=set()))


def datas(buttons):
    return [d for row in buttons or [] for _, d in row]


def test_offer_number_comes_from_site_address():
    assert offer_id({"source_url": SHOP + "15"}) == "15" and offer_id({"source_url": "https://www.shoxmarket.uz/product/7/"}) == "7"
    for bad in (None, "", "https://boshqa.uz/product/15", "https://shoxmarket.uz.evil.uz/product/1"):
        assert offer_id({"source_url": bad}) is None


def test_one_press_sends_lead_to_products_own_stream(shox):
    n = lead(shox, shox["saodat"])
    assert f"mk:send:{n}:{shox['saodat']}" in datas(shox["tg"].buttons[-1])
    assert shox["server"].orders == []  # tugma bosilmaguncha hech narsa ketmaydi
    press(shox, f"mk:send:{n}:{shox['saodat']}")
    o = shox["server"].orders[0]
    assert (o["api_key"], o["stream"], o["offer_id"], o["name"], o["phone"]) == ("kalit", "oqim-saodat", "27", "Ali", "+998901234567")
    text, buttons = shox["tg"].edits[-1][2], shox["tg"].edit_buttons[-1]
    assert "#777" in text and "Ali" in text and f"mk:send:{n}:{shox['saodat']}" not in datas(buttons)
    press(shox, f"mk:send:{n}:{shox['saodat']}")  # ikkinchi bosish
    assert len(shox["server"].orders) == 1 and "allaqachon" in shox["tg"].toasts[-1]


def test_two_quick_presses_send_once(shox):
    n = lead(shox, shox["saodat"])

    async def both():
        cb = lambda: shox["agent"].handle_telegram_update(_cb(f"mk:send:{n}:{shox['saodat']}"), admin_ids=set())  # noqa: E731
        await asyncio.gather(cb(), cb())
    run(both())
    assert len(shox["server"].orders) == 1


def test_unknown_product_is_chosen_then_confirmed(shox):
    n = lead(shox)
    assert f"mk:pick:{n}:0" in datas(shox["tg"].buttons[-1]) and not any(d.startswith("mk:send") for d in datas(shox["tg"].buttons[-1]))
    press(shox, f"mk:pick:{n}:0")
    shown = datas(shox["tg"].edit_buttons[-1])
    assert f"mk:set:{n}:{shox['quron']}" in shown and f"mk:set:{n}:{shox['oqimsiz']}" not in shown  # oqimi yo'qlar chiqmaydi
    press(shox, f"mk:set:{n}:{shox['quron']}")
    assert shox["server"].orders == [] and f"mk:send:{n}:{shox['quron']}" in datas(shox["tg"].edit_buttons[-1])
    press(shox, f"mk:send:{n}:{shox['quron']}")
    assert shox["server"].orders[0]["stream"] == "oqim-quron"


def test_second_product_goes_as_separate_order(shox):
    n = lead(shox, shox["saodat"])
    for p in ("saodat", "quron"):
        press(shox, f"mk:send:{n}:{shox[p]}")
    assert [o["offer_id"] for o in shox["server"].orders] == ["27", "18"]


def test_missing_stream_blocks_sending(shox):
    n = lead(shox, shox["oqimsiz"])
    assert "oqim" in shox["tg"].sent[-1][1].lower()
    press(shox, f"mk:send:{n}:{shox['oqimsiz']}")
    assert shox["server"].orders == [] and "oqim kiritilmagan" in shox["tg"].toasts[-1]


def test_rejection_reason_is_shown_and_can_be_retried(shox):
    n = lead(shox, shox["saodat"])
    shox["server"].reply = lambda: httpx.Response(200, json={"ok": False, "message": "Offer faol emas <b>"})
    press(shox, f"mk:send:{n}:{shox['saodat']}")
    assert "Offer faol emas &lt;b&gt;" in shox["tg"].edits[-1][2]
    shox["server"].reply = lambda: httpx.Response(200, json={"success": True, "id": 5})
    press(shox, f"mk:send:{n}:{shox['saodat']}")
    assert "#5" in shox["tg"].edits[-1][2] and len(shox["server"].orders) == 2


def test_no_answer_is_not_resent_by_accident(shox):
    """Javob kelmasa lid yetgan bo'lishi mumkin: oddiy tugma qayta yubormaydi, alohida «Qayta yuborish» kerak."""
    n = lead(shox, shox["saodat"])

    def boom():
        raise httpx.ReadTimeout("kutish tugadi")
    shox["server"].reply = boom
    press(shox, f"mk:send:{n}:{shox['saodat']}")
    assert "tekshiring" in shox["tg"].edits[-1][2] and f"mk:force:{n}:{shox['saodat']}" in datas(shox["tg"].edit_buttons[-1])
    press(shox, f"mk:send:{n}:{shox['saodat']}")
    assert len(shox["server"].orders) == 1
    shox["server"].reply = lambda: httpx.Response(200, json={"ok": True, "id": 9})
    press(shox, f"mk:force:{n}:{shox['saodat']}")
    assert len(shox["server"].orders) == 2 and "#9" in shox["tg"].edits[-1][2]


def test_product_removed_from_site_is_not_sent(shox):
    n = lead(shox, shox["saodat"])
    shox["server"].gone.add(SHOP + "27")
    press(shox, f"mk:send:{n}:{shox['saodat']}")
    assert shox["server"].orders == [] and not shox["db"].get_product(shox["saodat"])["in_stock"]


def test_sold_out_button_stops_ai_and_survives_site_sync(shox):
    a, db, pid = shox["agent"], shox["db"], shox["saodat"]
    n = lead(shox, pid)
    assert f"mk:out:{n}:{pid}" in datas(shox["tg"].buttons[-1])
    press(shox, f"mk:out:{n}:{pid}")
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


def test_buttons_absent_until_key_is_entered(shox):
    shox["agent"].market.api_key = lambda: ""
    lead(shox, shox["saodat"])
    assert not any(d.startswith("mk:") for d in datas(shox["tg"].buttons[-1]))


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
    assert main.agent.market.enabled and "juda-maxfiy-kalit-12345" not in client.get("/ulanishlar").text
    main.env.shox_api_key = ""
    main.db.kv_set("cfg:shox_api_key", "")


def more(s, text, mid, **kw):
    async def go():
        s["ai"].dm_queue.append(dm("xo'p", **kw))
        await s["agent"].handle_webhook(msg_event(BOOKS_IG, "ali", text, mid))
        await s["agent"].flush()
    run(go())


def test_corrected_phone_is_the_one_that_is_sent(shox):
    n = lead(shox, shox["saodat"])
    more(shox, "uzr, 93 765 43 21", "m2")
    assert "+998937654321" in shox["tg"].edits[-1][2]  # eski karta ham yangilandi
    press(shox, f"mk:send:{n}:{shox['saodat']}")
    assert shox["server"].orders[0]["phone"] == "+998937654321"


def test_product_named_after_phone_appears_on_card(shox):
    n = lead(shox)
    more(shox, "saodat asri kerak edi", "m2", product_id=shox["saodat"])
    assert f"mk:send:{n}:{shox['saodat']}" in datas(shox["tg"].edit_buttons[-1])


def test_later_interest_does_not_replace_ordered_product(shox):
    n = lead(shox, shox["saodat"])
    more(shox, "qur'on ham bormi", "m2", product_id=shox["quron"])
    assert shox["db"].get_lead(n)["data"]["product_id"] == shox["saodat"]


def test_same_number_never_deletes_hand_made_product(setup):  # noqa: F811
    db = setup["db"]
    db.set_offer(setup["saodat"], "27")  # shabloni bor — qo'lda sozlangan
    with pytest.raises(ValueError):
        db.set_offer(setup["grusha"], "27")
    assert db.get_product(setup["saodat"])["template"]


def test_only_admins_can_press_market_buttons(shox):
    n = lead(shox, shox["saodat"])
    run(shox["agent"].handle_telegram_update(_cb(f"mk:send:{n}:{shox['saodat']}", user=5), admin_ids={99}))
    assert shox["server"].orders == []


def test_connection_failure_can_be_retried(shox):
    n = lead(shox, shox["saodat"])

    def down():
        raise httpx.ConnectError("ulanmadi")
    shox["server"].reply = down
    press(shox, f"mk:send:{n}:{shox['saodat']}")
    assert "yuborilmadi" in shox["tg"].edits[-1][2]
    shox["server"].reply = lambda: httpx.Response(200, json={"ok": True, "id": 3})
    press(shox, f"mk:send:{n}:{shox['saodat']}")
    assert "#3" in shox["tg"].edits[-1][2]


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
