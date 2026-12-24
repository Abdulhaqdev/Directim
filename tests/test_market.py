"""Shoxmarket: mahsulot → oqim, lidni yuborish qoidalari, «tugagan» belgisi."""
import asyncio
from urllib.parse import parse_qs

import httpx
import pytest

from app.market import Market, offer_id
from tests.test_flow import BOOKS_IG, dm, msg_event, run, setup  # noqa: F401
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
    market = Market(db, api_key=lambda: "kalit", endpoint="https://api.shoxmarket.uz/create",
                      http=httpx.AsyncClient(transport=httpx.MockTransport(server)))
    db.set_offer(setup["saodat"], "27")
    db.update_product(setup["saodat"], stream="oqim-saodat")
    quron = db.upsert_product(name="Tajvidli Qur'on", category="Kitoblar", price=95000, source_url=SHOP + "18",
                              source="sayt:shoxmarket.uz", stream="oqim-quron")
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
    assert main.market.enabled and "juda-maxfiy-kalit-12345" not in client.get("/ulanishlar").text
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
