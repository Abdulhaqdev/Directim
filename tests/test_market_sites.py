"""Bir nechta CPA sayt: Shoxmarket, ZiyoMarket, Went. Mahsulot qaysi saytniki bo'lsa, havolasi, narxi va kaliti ham o'shaniki."""
from urllib.parse import parse_qs

import httpx
import pytest

from app.market import SITES, Market, offer_id, parse_link, site_of
from tests.test_flow import run, setup  # noqa: F401
from tests.test_panel import two  # noqa: F401


def offer(n, title="Mahsulot", price=99000, old=None, stock=10, **more):
    return {"id": n, "category_id": 7, "title": title, "description": "<p>Tabiiy <b>yog'</b></p>", "in_stock": stock,
            "image_url": f"https://market.went.uz/{n}.jpg", "price": {"base_price": price, "discount_price": old, "advertiser_price": 40000}, **more}


class Api:
    """Soxta CPA saytlar: /offer (sahifalab) va /create."""
    def __init__(self):
        self.offers, self.orders, self.down = {"went.uz": [], "ziyomarket.uz": []}, [], False

    def __call__(self, request):
        host = request.url.host
        if self.down:
            return httpx.Response(502, text="nginx")
        if request.url.path == "/create":
            self.orders.append((host, {k: v[0] for k, v in parse_qs(request.content.decode()).items()}))
            return httpx.Response(200, json={"success": True, "id": 5})
        if request.url.path == "/offer":
            items, page, size = self.offers[host.removeprefix("api.")], int(request.url.params["page"]), 2
            return httpx.Response(200, json={"success": True, "data": items[(page - 1) * size:page * size],
                                             "pagination": {"total": len(items), "page": page, "total_pages": -(-len(items) // size)}})
        return httpx.Response(200, text="<html>")


@pytest.fixture
def cpa(setup):  # noqa: F811
    api = Api()
    market = Market(setup["db"], api_key=lambda key: f"kalit-{key}", http=httpx.AsyncClient(transport=httpx.MockTransport(api)))
    return {**setup, "api": api, "market": market}


def test_each_site_is_recognised_by_its_address():
    for url, key, n in (("https://shoxmarket.uz/product/15", "shox", "15"), ("https://ziyomarket.uz/product/38/", "ziyo", "38"),
                        ("https://www.went.uz/product/352", "went", "352")):
        assert (site_of({"source_url": url}).key, offer_id({"source_url": url})) == (key, n)
    for bad in ("https://went.uz.yomon.uz/product/1", "https://xwent.uz/product/1", "https://went.uz/product/abc", None):
        assert site_of({"source_url": bad}) is None and offer_id({"source_url": bad}) is None
    assert parse_link("went.uz/product/352?stream=abc")[1] == "352" and parse_link("352") is None


def test_lead_goes_to_its_own_site_with_its_own_key(cpa):
    db, pid = cpa["db"], cpa["saodat"]
    db.update_product(pid, stream="oqim")
    lead = {"id": 1}
    for key in ("went", "ziyo", "shox"):  # raqam bir xil, sayt har xil: bu boshqa-boshqa mahsulot, takror emas
        db.set_offer(pid, "27", SITES[key].host)
        assert run(cpa["market"].send(lead, db.get_product(pid), "Ali", "+998901234567", "Admin")).status == "yuborildi"
    assert [(h, o["api_key"], o["offer_id"]) for h, o in cpa["api"].orders] == [
        ("api.went.uz", "kalit-went", "27"), ("api.ziyomarket.uz", "kalit-ziyo", "27"), ("api.shoxmarket.uz", "kalit-shox", "27")]
    again = run(cpa["market"].send(lead, db.get_product(pid), "Ali", "+998901234567", "Admin"))
    assert again.status == "takror" and len(cpa["api"].orders) == 3


def test_offers_are_read_from_all_pages(cpa):
    cpa["api"].offers["went.uz"] = [offer(3, old=150000), offer(2, "Test mahsulot"), offer(1, price=452000, old=158000), offer(4, price=None), offer(5, stock=0)]
    got = {o["id"]: o for o in run(cpa["market"].offers(SITES["went"]))}
    assert set(got) == {1, 3, 5}  # sinov va narxsiz mahsulot sotuvga chiqmaydi
    assert (got[3]["price"], got[3]["old_price"], got[3]["commission"], got[3]["stock"]) == (99000, 150000, 40000, 10)
    assert got[1]["old_price"] is None  # «eski narx» hozirgisidan arzon bo'lsa, chegirma emas
    assert got[3]["description"] == "Tabiiy yog'"


def test_linked_products_follow_the_site(cpa):
    db, api, went = cpa["db"], cpa["api"], SITES["went"]
    api.offers["went.uz"] = [offer(1, "Asal"), offer(2, "Yog'"), offer(9, "Begona")]
    ids = run(cpa["market"].add(went, {1, 2}, "Salomatlik"))
    assert len(ids) == 2 and len([p for p in db.list_products() if site_of(p) is went]) == 2
    db.update_product(ids[0], name="Tog' asali")
    api.offers["went.uz"] = [offer(1, "Asal", price=120000), offer(9, "Begona")]
    run(cpa["market"].refresh())
    first, second = db.get_product(ids[0]), db.get_product(ids[1])
    assert (first["name"], first["price"], first["category"], first["in_stock"]) == ("Tog' asali", 120000, "Salomatlik", 1)
    assert second["in_stock"] == 0  # saytdan olib tashlangan
    api.offers["went.uz"].append(offer(2, "Yog'"))
    run(cpa["market"].refresh())
    assert db.get_product(ids[1])["in_stock"] == 1


@pytest.mark.parametrize("breakage", ["down", "empty"])
def test_broken_site_does_not_empty_the_catalog(cpa, breakage):
    db, api = cpa["db"], cpa["api"]
    api.offers["went.uz"] = [offer(1, "Asal")]
    pid = run(cpa["market"].add(SITES["went"], {1}, "Salomatlik"))[0]
    api.down, api.offers["went.uz"] = breakage == "down", []
    run(cpa["market"].refresh())
    assert db.get_product(pid)["in_stock"] == 1 and db.get_product(pid)["price"] == 99000


def test_panel_picks_products_from_site(two, monkeypatch):  # noqa: F811
    main, client, (a, _) = two
    api = Api()
    monkeypatch.setattr(main.market, "http", httpx.AsyncClient(transport=httpx.MockTransport(api)))
    api.offers["went.uz"] = [offer(351, "Chumoli yog'i"), offer(352, "Olxo'ri detox")]
    page = client.get("/mahsulotlar/cpa/went").text
    assert "Chumoli yog&#39;i" in page and "40 000" in page
    assert "Kategoriya" in client.post("/mahsulotlar/cpa/went", data={"tanlandi": ["352"], "kategoriya": " "}).text
    assert "1 ta mahsulot" in client.post("/mahsulotlar/cpa/went", data={"tanlandi": ["352", "9999"], "kategoriya": "Salomatlik"}).text
    mine = next(p for p in main.db.list_products() if p["source_url"] == "https://went.uz/product/352")
    assert mine["category"] == "Salomatlik" and mine["source"] == "sayt:went.uz"
    assert client.get("/mahsulotlar/cpa/went").text.count('name="tanlandi"') == 1  # qo'shilgani qayta tanlanmaydi
    # butun Went'ni yuklab olish o'rniga tanlash sahifasi ochiladi
    r = client.post("/mahsulotlar/sayt", data={"url": "went.uz"}, follow_redirects=False)
    assert r.headers["location"].startswith("/mahsulotlar/cpa/went")
    assert client.get("/mahsulotlar/cpa/yoq").status_code == 404
    api.down = True
    main.market.forget()
    assert "javob bermayapti" in client.get("/mahsulotlar/cpa/went").text
    main.db.delete_product(mine["id"])


def test_panel_links_product_to_chosen_site(two):  # noqa: F811
    main, client, _ = two
    pid = main.db.upsert_product(name="Bog'lanadigan", category="Dekor", price=1000)
    save = lambda **f: client.post("/oqimlar", data={f"{k}_{pid}": v for k, v in f.items()}).text
    url = lambda: main.db.get_product(pid)["source_url"]
    save(sayt="went", raqam="352", oqim="abc")
    assert url() == "https://went.uz/product/352" and main.db.get_product(pid)["stream"] == "abc"
    save(sayt="ziyo", raqam="352", oqim="abc")
    assert url() == "https://ziyomarket.uz/product/352"
    save(sayt="ziyo", raqam="https://shoxmarket.uz/product/9999", oqim="abc")  # havola qo'yilsa, sayti o'zidan aniqlanadi
    assert url() == "https://shoxmarket.uz/product/9999"
    save(sayt="shox", raqam="", oqim="abc")
    assert not url()
    main.db.delete_product(pid)


def test_keys_are_saved_separately(two, monkeypatch):  # noqa: F811
    main, client, _ = two
    for k in ("shox", "ziyo", "went"):
        monkeypatch.setattr(main.env, f"{k}_api_key", "")
    client.post("/ulanishlar", data={"went_api_key": "WENT-MAXFIY-KALIT-1"})
    assert main.market.api_key("went") == "WENT-MAXFIY-KALIT-1" and not main.market.api_key("ziyo")
    client.post("/ulanishlar", data={"went_api_key": ""})  # bo'sh qoldirilsa eskisi saqlanadi
    page = client.get("/ulanishlar").text
    assert main.env.went_api_key and "WENT-MAXFIY-KALIT-1" not in page and "ZiyoMarket" in page
    main.db.kv_set("cfg:went_api_key", "")
