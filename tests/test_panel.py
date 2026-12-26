"""Panel testlari: profillar bir-biriga aralashmasligi va chat ko'rinishi."""
from datetime import datetime, timedelta, timezone

import pytest

from app import panel_view as view
from app.db import DB, iso, now
from app.instagram import IGError
from tests.test_flow import run


@pytest.fixture
def two(monkeypatch):
    """Ikki Instagram profili; har birida bittadan dialog, komment, savol va xotira."""
    from fastapi.testclient import TestClient
    import app.main as main
    main.env.admin_password = "parol"
    main.login_guard.clear()
    ids = [main.db.add_account(name=n, ig_username=n.lower(), ig_user_id=f"ig-{n}-{now().timestamp()}", ig_token="t", categories="*")
           for n in ("Kitobxona", "Soatxona")]
    main.agent.reload()
    for n, pid in zip(("kitob", "soat"), ids):
        c = main.db.ensure_conv(pid, f"{n}-mijoz", f"{n}_mijoz", n.title())
        main.db.add_message(c["id"], "user", f"{n} haqida savol")
        main.db.add_comment(id=f"{n}-{pid}", account_id=pid, media_id="p", user_id=f"{n}-mijoz", username=f"{n}_komment", text="zo'r", category="SAVOL", action="")
        main.db.add_gap(pid, f"{n} savoli?")
        main.db.add_memory(f"{n} xotirasi", "javob", pid, None, "panel")
    main.db.add_memory("umumiy xotira", "javob", None, None, "panel")
    client = TestClient(main.app)
    client.post("/kirish", data={"parol": "parol"})
    yield main, client, ids
    for pid in ids:
        main.db._exec("DELETE FROM accounts WHERE id=?", (pid,))
    main.agent.reload()


@pytest.mark.parametrize("path,ours,theirs", [
    ("/dialoglar", "kitob_mijoz", "soat_mijoz"), ("/kommentlar", "kitob_komment", "soat_komment"),
    ("/savollar", "kitob savoli?", "soat savoli?"), ("/xotira", "kitob xotirasi", "soat xotirasi")])
def test_pages_show_only_selected_profile(two, path, ours, theirs):
    _, client, (a, b) = two
    page = client.get(f"{path}?profil={a}").text
    assert ours in page and theirs not in page
    assert ours in client.get(path).text  # tanlov eslab qolinadi
    page = client.get(f"{path}?profil={b}").text
    assert theirs in page and ours not in page


def test_shared_memory_is_visible_in_every_profile(two):
    _, client, ids = two
    for pid in ids:
        assert "umumiy xotira" in client.get(f"/xotira?profil={pid}").text


def test_opening_dialog_switches_to_its_profile(two):
    """Telegram'dagi havoladan boshqa profil dialogi ochilsa, panel ham o'sha profilga o'tadi."""
    _, client, (a, b) = two
    client.get(f"/dialoglar?profil={a}")
    page = client.get(f"/dialog/{b}:soat-mijoz").text
    assert "kitob_mijoz" not in page and "soat haqida savol" in page
    assert "soat_mijoz" in client.get("/dialoglar").text


def test_failed_operator_message_is_reported(two, monkeypatch):
    main, client, (a, _) = two

    async def fail(*_a, **_k):
        raise IGError(400, "oyna yopilgan", "messages")

    monkeypatch.setattr(main.agent, "send_dm", fail)
    page = client.post(f"/dialog/{a}:kitob-mijoz/yuborish", data={"matn": "Salom"}).text
    assert "Xabar yuborilmadi" in page


def test_composer_closed_when_instagram_window_closed(two):
    main, client, (a, _) = two
    url = f"/dialog/{a}:kitob-mijoz"
    assert 'name="matn"' in client.get(url).text
    main.db._exec("UPDATE messages SET created_at=? WHERE conv_id=?", (iso(now() - timedelta(days=2)), f"{a}:kitob-mijoz"))
    assert 'name="matn"' not in client.get(url).text


# ===================== Dialoglar ro'yxati =====================
def conv(db, who, text="salom", **fields):
    c = db.ensure_conv(1, who, who, who.title())
    db.add_message(c["id"], "user", text)
    if fields:
        db.update_conv(c["id"], **fields)
    return c["id"]


def names(rows):
    return [r["username"] for r in rows]


def test_list_is_ordered_by_last_message_not_by_edits():
    db = DB(":memory:")
    first = conv(db, "ali")
    conv(db, "vali")
    db.update_conv(first, ai_enabled=0)  # AI'ni o'chirish yoki ochib ko'rish tartibni o'zgartirmaydi
    db.mark_seen(first)
    assert names(db.list_convs(1)) == ["vali", "ali"]


def test_unread_until_opened_or_answered_by_operator():
    db = DB(":memory:")
    a, b = conv(db, "ali"), conv(db, "vali")
    assert all(r["unread"] for r in db.list_convs(1))
    db.mark_seen(a)
    db.add_message(b, "operator", "javob")
    assert not any(r["unread"] for r in db.list_convs(1))
    db.add_message(a, "user", "yana")
    assert names(db.list_convs(1, filtr="yangi")) == ["ali"]


def test_operator_needed_until_operator_writes():
    db = DB(":memory:")
    a = conv(db, "ali", handoff_sent=1)
    db.add_message(a, "assistant", "Operator bog'lanadi")
    conv(db, "vali")
    assert names(db.list_convs(1, filtr="operator")) == ["ali"] and db.attention()[1]["operator"] == 1
    db.add_message(a, "operator", "Salom, men operatorman")
    assert db.list_convs(1, filtr="operator") == [] and not db.attention().get(1, {}).get("operator")


def test_search_by_name_phone_and_text():
    db = DB(":memory:")
    conv(db, "ali", phone="+998901234567")
    conv(db, "vali", text="Saodat asri bormi")
    assert names(db.list_convs(1, q="@ali")) == ["vali", "ali"]
    assert names(db.list_convs(1, q="90 123 45")) == ["ali"]
    assert names(db.list_convs(1, q="saodat")) == ["vali"]
    assert db.list_convs(1, q="%") == []
    assert names(db.list_convs(1, filtr="lid")) == ["ali"]


def test_existing_dialogs_are_not_all_unread_after_upgrade(tmp_path):
    path = str(tmp_path / "a.db")
    db = DB(path)
    conv(db, "ali")
    db._exec("ALTER TABLE conversations DROP COLUMN unread")
    db.conn.close()
    assert not DB(path).list_convs(1)[0]["unread"]


# ===================== Chat ko'rinishi =====================
def test_message_notes_are_separated_from_text():
    assert view.message_parts("[Mijoz story'ga javob yozdi] narxi?") == (["Story'ga javob yozdi"], "narxi?")
    assert view.message_parts("[Mijoz rasm yubordi] [Mijoz rasm yubordi]") == (["Rasm yubordi", "Rasm yubordi"], "")
    assert view.message_parts("[Kommentda yozdi] narxi?") == (["Kommentda yozdi"], "narxi?")
    assert view.message_parts("[5] dona kerak") == ([], "[5] dona kerak")


def test_thread_groups_messages_and_splits_by_time():
    t = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
    msg = lambda role, text, minutes: {"role": role, "text": text, "source": "dm", "created_at": iso(t + timedelta(minutes=minutes))}
    items = view.thread([msg("user", "salom", 0), msg("user", "narxi?", 1), msg("assistant", "269 000", 2), msg("user", "rahmat", 180)])
    assert [(i["kind"], len(i.get("items", []))) for i in items] == [("time", 0), ("user", 2), ("assistant", 1), ("time", 0), ("user", 1)]


@pytest.mark.parametrize("delta,text", [(timedelta(seconds=20), "hozir"), (timedelta(minutes=5), "5 daq"), (timedelta(hours=3), "3 soat"),
                                        (timedelta(days=2), "2 kun"), (timedelta(days=15), "2 hafta")])
def test_short_time(delta, text):
    assert view.ago(iso(now() - delta)) == text


def test_pause_end_is_short():
    """Suhbat tepasidagi «… gacha jim» yozuvi telefonda bir qatorga sig'ishi kerak."""
    from datetime import datetime, timedelta
    from app import panel_view as view
    noon = datetime.now(view.TASHKENT).replace(hour=12, minute=5, second=0, microsecond=0)
    assert view.until(noon.isoformat()) == "12:05"
    assert view.until((noon + timedelta(days=1)).isoformat()) == "ertaga 12:05"
    assert view.until((noon + timedelta(days=5)).isoformat()) == (noon + timedelta(days=5)).strftime("%d.%m %H:%M")
    assert view.until(None) == ""


# ===================== Boshqaruv agenti =====================
def test_control_page_escapes_customer_text(two):
    """Mijoz ismi yoki matni suhbatga tushsa ham, sahifadagi skript ichidan «chiqib ketmasin»."""
    main, client, _ = two
    main.db.add_control_message("assistant", "Mijoz: </script><script>alert(1)</script>")
    page = client.get("/boshqaruv").text
    assert "<script>alert(1)" not in page and "Mijoz: " in page


def test_control_agent_reads_dialog_and_counts_like_panel(tmp_path):
    from app.control import ControlAgent
    db = DB(str(tmp_path / "b.db"))
    acc = db.add_account(name="Boshqaruv", ig_user_id="bq1", ig_username="bq", ig_token="t", active=1)
    c = db.ensure_conv(acc, "bq-ali", "ali", "Ali")
    db.add_message(c["id"], "user", "operator kerak")
    db.update_conv(c["id"], handoff_sent=1, last_user_at=iso(now()), lead_data={"interest": "Kitob"})

    class A:
        def dm_window_open(self, _): return True
    ctl = ControlAgent(db, A(), tg=None)
    assert ctl._t_dialogni_oqish(c["id"])["lid"] == {"interest": "Kitob"}
    count = lambda: (db.period_report(1, acc)[0]["operator_kerak_dialoglar"], len(ctl._t_dialoglar(profil_id=acc, filtr="operator_kerak")))
    assert count() == (1, 1)
    db.add_message(c["id"], "operator", "Salom, yordam beraman")  # operator javob berdi: panelda ham belgi yo'qoladi
    assert count() == (0, 0)


def test_panel_link_survives_login(two):
    """Telegram'dagi «Panelda ochish»: parol so'ralsa ham, kirgach aynan shu suhbat ochiladi."""
    main, client, _ = two
    from fastapi.testclient import TestClient
    guest = TestClient(main.app, client=("10.9.8.7", 1))
    r = guest.get("/dialog/1%3Aali", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/kirish?keyin=%2Fdialog%2F1%253Aali"
    page = guest.get(r.headers["location"]).text
    assert 'name="keyin" value="/dialog/1%3Aali"' in page
    r = guest.post("/kirish", data={"parol": "xato", "keyin": "/dialog/1%3Aali"}, follow_redirects=False)
    assert r.headers["location"] == "/kirish?xato=1&keyin=%2Fdialog%2F1%253Aali"
    r = guest.post("/kirish", data={"parol": "parol", "keyin": "/dialog/1%3Aali"}, follow_redirects=False)
    assert r.headers["location"] == "/dialog/1%3Aali"
    for bad in ("https://yomon.uz", "//yomon.uz", "/\\yomon.uz", "/\t/yomon.uz", ""):
        r = guest.post("/kirish", data={"parol": "parol", "keyin": bad}, follow_redirects=False)
        assert r.headers["location"] == "/"


def test_sample_lead_looks_like_the_real_one(two, monkeypatch):
    main, client, _ = two
    sent = []

    async def send(text, *_, buttons=None, **__):
        sent.append((text, buttons))
        return len(sent)

    async def topics(*_):
        return ""
    monkeypatch.setattr(main.tg, "send", send)
    monkeypatch.setattr(main.tg, "setup_topics", topics)
    monkeypatch.setattr(main.env, "telegram_bot_token", "t")
    monkeypatch.setattr(main.env, "telegram_chat_id", "-1")
    assert "5 ta namuna" in client.post("/telegram/namuna").text
    text, buttons = next(x for x in sent if "Telefon:" in x[0])
    assert "Ism: <code>Malika</code>\nTelefon: <code>+998901234567</code>\n\nHolat: Chatbot javob berdi" in text
    assert buttons == [[("Shoxmarket'ga yuborish", "demo:1")], [("Qo'lda kiritdim", "demo:2")]]
