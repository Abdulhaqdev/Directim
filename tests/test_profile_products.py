"""Profil mahsulotlari: har profil o'zi sotadiganini belgilab tanlaydi va mahsulotga o'z oqimini yozadi."""
import pytest

from app.db import DB
from app.market import problem
from tests.test_flow import setup  # noqa: F401
from tests.test_market import datas, lead, press, shox  # noqa: F401
from tests.test_panel import two  # noqa: F401


@pytest.fixture
def shop():
    db = DB(":memory:")
    ids = {n: db.upsert_product(name=n, category=c, price=1000) for n, c in (("Saodat", "Kitoblar"), ("Qur'on", "Kitoblar"), ("Soat", "Dekor"))}
    return db, db.add_account(name="A", categories="*"), db.add_account(name="B", categories="*"), ids


def names(db, acc):
    return {p["name"] for p in db.products_of(db.get_account(acc))}


def save(db, acc, ids, *chosen, streams=None, shown=None):
    db.set_account_products(acc, set(shown or ids.values()), {ids[n] for n in chosen}, streams or {})


def test_choice_belongs_to_one_profile(shop):
    db, a, b, ids = shop
    save(db, a, ids, "Saodat")
    assert names(db, a) == {"Saodat"} and names(db, b) == set(ids)


def test_new_product_joins_only_fully_chosen_category(shop):
    db, a, b, ids = shop
    save(db, a, ids, "Saodat", "Soat")  # Dekor to'liq, Kitoblar qisman
    for name, cat in (("Yangi soat", "Dekor"), ("Yangi kitob", "Kitoblar"), ("Gilam", "Uy")):
        db.upsert_product(name=name, category=cat, price=1)
    assert names(db, a) == {"Saodat", "Soat", "Yangi soat"}


def test_everything_chosen_means_whole_catalog(shop):
    db, a, _, ids = shop
    save(db, a, ids, "Saodat")
    save(db, a, ids, *ids)
    db.upsert_product(name="Gilam", category="Uy", price=1)
    assert names(db, a) == {*ids, "Gilam"}


def test_nothing_chosen_means_nothing(shop):
    db, a, _, ids = shop
    save(db, a, ids)
    assert names(db, a) == set()


def test_product_added_while_page_was_open_does_not_break_category(shop):
    db, a, _, ids = shop
    db.update_account(a, categories="Kitoblar")
    db.upsert_product(name="Yangi kitob", category="Kitoblar", price=1)
    save(db, a, ids, "Saodat", "Qur'on")  # sahifada yangi kitob hali ko'rinmagan edi
    assert names(db, a) == {"Saodat", "Qur'on", "Yangi kitob"}


def test_category_name_with_comma_is_still_selectable(shop):
    db, a, _, ids = shop
    ids["Krem"] = db.upsert_product(name="Krem", category="Sog'liq, go'zallik", price=1)
    save(db, a, ids, "Krem")
    assert names(db, a) == {"Krem"}


def test_profile_stream_wins_and_common_one_is_fallback(shop):
    db, a, b, ids = shop
    pid = ids["Saodat"]
    db.update_product(pid, stream="umumiy")
    save(db, a, ids, *ids, streams={pid: " a-oqimi "})
    assert db.get_product(pid, a)["stream"] == "a-oqimi" and db.get_product(pid, b)["stream"] == "umumiy"
    assert db.get_product(pid)["stream"] == "umumiy"
    assert next(p for p in db.products_of(db.get_account(a)) if p["id"] == pid)["stream"] == "a-oqimi"
    save(db, a, ids, *ids, streams={pid: ""})
    assert db.get_product(pid, a)["stream"] == "umumiy"


def test_merge_and_delete_keep_choice_and_leave_no_trash(shop):
    db, a, _, ids = shop
    copy = db.upsert_product(name="Saodat (sayt)", category="Boshqa", price=5, source_url="https://shoxmarket.uz/product/27", source="sayt:shoxmarket.uz")
    ids["nusxa"] = copy
    save(db, a, ids, "nusxa", streams={copy: "a-oqimi"})
    db.set_offer(ids["Saodat"], "27")  # nusxa o'z mahsulotimizga qo'shildi
    assert names(db, a) == {"Saodat"} and db.get_product(ids["Saodat"], a)["stream"] == "a-oqimi"
    db.delete_product(ids["Saodat"])
    assert db._all("SELECT * FROM account_products") == []


def test_ai_sees_only_chosen_products(setup):  # noqa: F811
    db, agent = setup["db"], setup["agent"]
    prof = next(iter(agent.profiles.values()))
    one, two_ = (db.upsert_product(name=n, category="Kitoblar", price=777) for n in ("Tanlangan kitob", "Boshqa kitob"))
    db.set_account_products(prof.id, {p["id"] for p in db.list_products()}, {one}, {})
    agent.reload()
    text = agent.knowledge(agent.profiles[prof.id])
    assert "Tanlangan kitob" in text and "Boshqa kitob" not in text


def test_lead_goes_to_profiles_own_stream(shox):  # noqa: F811
    db, pid = shox["db"], shox["saodat"]
    n = lead(shox, pid)
    acc = db.get_lead(n)["account_id"]
    db.set_account_products(acc, {pid}, {pid}, {pid: "profil-oqimi"})
    press(shox, f"mk:send:{n}:{pid}")
    assert shox["server"].orders[0]["stream"] == "profil-oqimi"


def test_button_appears_when_only_profile_stream_exists(shox):  # noqa: F811
    db, pid = shox["db"], shox["oqimsiz"]
    assert problem(db.get_product(pid))
    acc = next(iter(shox["agent"].profiles))
    db.set_account_products(acc, {pid}, {pid}, {pid: "profil-oqimi"})
    n = lead(shox, pid)
    assert f"mk:send:{n}:{pid}" in datas(shox["tg"].buttons[-1])
    press(shox, f"mk:pick:{n}:0")
    assert f"mk:set:{n}:{pid}" in datas(shox["tg"].edit_buttons[-1])


@pytest.fixture
def panel(two):  # noqa: F811
    main, client, (a, b) = two
    ids = [main.db.upsert_product(name=n, category=c, price=1) for n, c in (("Sinov kitob", "Sinov K"), ("Sinov soat", "Sinov S"))]
    yield main, client, a, b, ids
    for pid in ids:
        main.db.delete_product(pid)


def test_panel_saves_choice_and_stream(panel):
    main, client, a, b, (book, clock) = panel
    page = client.get(f"/profil/{a}").text
    assert f'name="tanlandi" value="{book}" checked' in page and f'name="oqim_{book}"' in page
    shown = [p["id"] for p in main.db.list_products()]
    r = client.post(f"/profil/{a}/mahsulotlar", data={"korindi": shown, "tanlandi": [book], f"oqim_{book}": "a-kalit"})
    assert r.status_code == 200 and "a-kalit" in r.text
    assert [p["id"] for p in main.agent.products_for(main.agent.profiles[a])] == [book]
    assert clock in [p["id"] for p in main.agent.products_for(main.agent.profiles[b])]
    page = client.get(f"/profil/{a}").text
    assert f'name="tanlandi" value="{book}" checked' in page and f'name="tanlandi" value="{clock}" checked' not in page
    assert "1 ta mahsulot" in client.get("/profillar").text
    assert "Kitobxona" in client.get("/oqimlar").text  # umumiy sahifada profilning o'z oqimi borligi aytiladi


def test_saving_other_profile_fields_keeps_choice(panel):
    main, client, a, _, (book, _) = panel
    main.db.set_account_products(a, {p["id"] for p in main.db.list_products()}, {book}, {})
    client.post(f"/profil/{a}", data={"name": "Kitobxona", "business_text": "yangi matn", "active": "1"})
    assert [p["id"] for p in main.agent.products_for(main.agent.profiles[a])] == [book]


def test_catalog_bigger_than_form_limit_is_saved(panel):
    main, client, a, _, (book, _) = panel
    data = {"korindi": [book], "tanlandi": [book], **{f"oqim_{10**6 + i}": "" for i in range(1500)}, f"oqim_{book}": "oxirgi"}
    assert client.post(f"/profil/{a}/mahsulotlar", data=data).status_code == 200
    assert main.db.get_product(book, a)["stream"] == "oxirgi"
