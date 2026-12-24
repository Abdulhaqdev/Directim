"""Profil bo'yicha AI javob berishini yoqish va o'chirish."""
import re

import pytest

from app.db import conv_key
from tests.test_flow import BOOKS_IG, KIDS_IG, cm, comment_event, dm, msg_event, run, setup  # noqa: F401
from tests.test_panel import two  # noqa: F401


def switch(s, on, who="books"):
    s["db"].update_account(s[who], ai_on=int(on))
    s["agent"].reload()


def test_switched_off_profile_is_silent_but_keeps_leads(setup):  # noqa: F811
    a, ai, db = setup["agent"], setup["ai"], setup["db"]
    switch(setup, False)

    async def go():
        await a.handle_webhook(msg_event(BOOKS_IG, "ali", "90 765 43 21", "m1"))
        await a.handle_webhook(comment_event(BOOKS_IG, "k1", "vali", "vali", "narxi?"))
        ai.dm_queue.append(dm("Salom!"))
        await a.handle_webhook(msg_event(KIDS_IG, "gani", "salom", "m2"))  # boshqa profilga ta'sir qilmaydi
        await a.flush()
    run(go())
    assert setup["ig_books"].dms == [] and setup["ig_books"].replies == [] and len(ai.calls) == 1
    assert [t for _, t in setup["ig_kids"].dms] == ["Salom!"]
    assert [x["phone"] for x in db.list_leads()] == ["+998907654321"]


def test_switching_off_stops_reply_that_is_about_to_be_written(setup):  # noqa: F811
    a, db = setup["agent"], setup["db"]
    a.debounce = 0.2

    async def go():
        await a.handle_webhook(msg_event(BOOKS_IG, "ali", "olaman 90 765 43 21", "m1"))
        switch(setup, False)
        await a.flush()
    run(go())
    assert setup["ai"].calls == [] and setup["ig_books"].dms == []
    assert [x["phone"] for x in db.list_leads()] == ["+998907654321"]  # raqam yo'qolmadi
    assert not db.get_conv(conv_key(setup["books"], "ali"))["reply_due"]


@pytest.mark.parametrize("ai_on,cfg,key", [
    (1, "", "on"), (0, "", "off"), (1, "test_rejimi:\n  yoqilgan: true\n  usernamelar: []\n", "off"),
    (1, "test_rejimi:\n  yoqilgan: true\n  usernamelar: [men]\n", "test"), (1, "direct:\n  yoqilgan: false\n", "comments")])
def test_state_tells_the_truth(setup, ai_on, cfg, key):  # noqa: F811
    db, a = setup["db"], setup["agent"]
    db.update_account(setup["books"], ai_on=ai_on, settings_yaml=cfg)
    a.reload()
    assert a.ai_state(db.get_account(setup["books"]))[0] == key
    db.update_account(setup["books"], active=0)
    a.reload()
    assert a.ai_state(db.get_account(setup["books"]))[0] == "off"


def checked(html):
    return re.findall(r'role="switch" aria-checked="(\w+)"', html)


def test_panel_switch(two):  # noqa: F811
    main, client, (a, b) = two
    main.db.update_account(a, settings_yaml="test_rejimi:\n  yoqilgan: true\n  usernamelar: []\neslatma:\n  yoqilgan: false\n")
    main.agent.reload()
    assert set(checked(client.get(f"/dialoglar?profil={a}").text)) == {"false"}  # bo'sh test ro'yxati ham «jim»
    r = client.post(f"/profil/{a}/ai", data={"holat": "yoq", "qaytish": f"/dialog/{a}%3Akitob-mijoz"}, follow_redirects=False)
    assert r.headers["location"].startswith(f"/dialog/{a}%3Akitob-mijoz?ok=")
    page = client.get(f"/dialoglar?profil={a}").text
    assert set(checked(page)) == {"true"} and "AI javob beryapti" in page
    cfg = main.agent.profiles[a].cfg
    assert cfg.get("test_rejimi.yoqilgan") is False and cfg.get("eslatma.yoqilgan") is False
    client.post(f"/profil/{a}/ai", data={"holat": "ochir"})
    assert set(checked(client.get(f"/dialoglar?profil={a}").text)) == {"false"}
    assert "Bu profilda AI o&#39;chirilgan" in client.get(f"/dialog/{a}:kitob-mijoz").text
    assert main.agent.ai_state(main.db.get_account(b))[0] == "on"
    assert client.post("/profil/999999/ai", data={"holat": "yoq"}).status_code == 404
    r = client.post(f"/profil/{a}/ai", data={"holat": "ochir", "qaytish": "//yomon.uz"}, follow_redirects=False)
    assert r.headers["location"].startswith("/?ok=")


def test_saving_profile_settings_keeps_switch(two):  # noqa: F811
    main, client, (a, _) = two
    client.post(f"/profil/{a}/ai", data={"holat": "ochir"})
    client.post(f"/profil/{a}", data={"name": "Kitobxona", "active": "1"})
    client.post(f"/profil/{a}/sozlamalar", data={"direct.yoqilgan": "1"})
    assert main.agent.ai_state(main.db.get_account(a))[0] == "off"


def test_panel_confirms_switch_and_hides_misleading_hints(two):  # noqa: F811
    main, client, (a, _) = two
    conv = f"{a}:kitob-mijoz"
    main.db.update_conv(conv, reply_due="2099-01-01T00:00:00+00:00")
    before = client.get(f"/dialog/{conv}").text
    assert "AI javobini kutmoqda" in before and "AI&#39;ni to&#39;xtatish" in before
    for page in ("/", "/dialoglar", f"/dialog/{conv}"):  # tugma bosilgan sahifada natija yozuvi ko'rinadi
        client.post(f"/profil/{a}/ai", data={"holat": "yoq"})
        assert "AI jim turadi" in client.post(f"/profil/{a}/ai", data={"holat": "ochir", "qaytish": page}).text, page
    after = client.get(f"/dialog/{conv}").text
    assert "AI javobini kutmoqda" not in after and "AI&#39;ni to&#39;xtatish" not in after
