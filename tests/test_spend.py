"""Claude krediti: sarf hisobi va qolgan summa; o'zbekcha javob yozuvi; AI jim payt lid yo'qolmasligi."""
from types import SimpleNamespace

import pytest

from app import spend
from app.ai import DMResult
from app.db import DB
from app.lang import fix_mixed
from tests.test_flow import BOOKS_IG, dm, msg_event, run, setup  # noqa: F401
from tests.test_panel import two  # noqa: F401


def use(inp=0, out=0, read=0, write=0):
    return SimpleNamespace(input_tokens=inp, output_tokens=out, cache_read_input_tokens=read, cache_creation_input_tokens=write)


def test_price_of_each_token_kind():
    assert spend.cost("claude-haiku-5-5", use(inp=50_000)) == pytest.approx(0.005)
    assert spend.cost("claude-haiku-5-5", use(out=1_000_000)) == pytest.approx(0.50)
    assert spend.cost("claude-opus-5-5", use(inp=1_000_000, out=1_000_000, read=1_000_000, write=1_000_000)) == pytest.approx(4 + 20 + .2 + 5)
    # Haiku 5.5: 100 000 tokendan uzun so'rov (kesh bilan birga) 5 barobar qimmat
    assert spend.cost("claude-haiku-5-5", use(inp=1_000, read=100_000, out=1_000)) == pytest.approx((1_000 * .5 + 100_000 * .05 + 1_000 * 2.5) / 1e6)


def test_dated_model_name_is_recognised_and_unknown_is_not_free():
    assert spend.cost("claude-haiku-5-5-20260901", use(out=1_000_000)) == pytest.approx(0.50)
    assert spend.cost("boshqa-model", use(out=1_000_000)) is None


def test_balance_goes_down_with_use():
    db = DB(":memory:")
    s = spend.Spend(db)
    s.note("claude-haiku-5-5", use(out=1_000_000))       # qoldiq kiritilmasdan oldingi sarf hisobga kirmaydi
    assert s.summary()["left"] is None and s.summary()["today"] == pytest.approx(.5)
    s.set_balance(10)
    s.note("claude-haiku-5-5", use(out=2_000_000))
    x = s.summary()
    assert x["left"] == pytest.approx(9) and x["today"] == pytest.approx(1.5) and x["month"] == pytest.approx(1.5)
    assert not x["low"]
    s.note("claude-haiku-5-5", use(out=17_000_000))
    assert s.summary()["left"] == pytest.approx(.5) and s.summary()["low"]


def test_unpriced_model_is_reported():
    s = spend.Spend(DB(":memory:"))
    s.note("boshqa-model", use(out=5))
    assert s.summary()["unpriced"] == ["boshqa-model"]


def test_panel_shows_and_saves_balance(two, monkeypatch):  # noqa: F811
    main, client, _ = two
    monkeypatch.setattr(main.agent, "ai", SimpleNamespace(problem=""))
    r = client.post("/ulanishlar/kredit", data={"qoldiq": " $12,50 "})
    assert "12.50" in r.text
    main.agent.spend.note("claude-haiku-5-5", use(out=1_000_000))
    assert "12.00" in client.get("/ulanishlar").text
    for bad in ("yo'q", "-3", "nan", ""):
        assert "raqam" in client.post("/ulanishlar/kredit", data={"qoldiq": bad}).text.lower()
    assert "12.00" in client.get("/ulanishlar").text
    main.db.kv_set("claude_credit", "")


# --- yozuv ---
@pytest.mark.parametrize("bad,good", [
    ("рақамингизни қолдиring", "рақамингизни қолдиринг"), ("Қайси ранг керakligini ёzib юборing", "Қайси ранг кераклигини ёзиб юборинг"),
    ("BabyNestни юборамиз, Telegramга ёзинг", "BabyNestни юборамиз, Telegramга ёзинг"),
    ("Нархи 149 000 сўм, iQIBLA узук", "Нархи 149 000 сўм, iQIBLA узук"),
    ("Assalomu alaykum, operatorимиз yozadi", "Assalomu alaykum, operatorimiz yozadi"),
    ("Здравствуйте! Cкидка есть", "Здравствуйте! Скидка есть")])
def test_letters_of_two_alphabets_are_not_mixed_in_a_word(bad, good):
    assert fix_mixed(bad) == good


def test_reply_is_cleaned_before_sending():
    assert dm("телефон рақамингизни қолдиring").reply == "телефон рақамингизни қолдиринг"
    assert "pattern" not in str(DMResult.model_json_schema()["properties"]["reply"])


# --- rasm: AI ishlamay turganda kelgan bo'lsa ham ko'rsatiladi ---
def test_saved_photo_reaches_ai_after_restart(setup, tmp_path):  # noqa: F811
    a, ai, db = setup["agent"], setup["ai"], setup["db"]
    a.media_dir = tmp_path
    (tmp_path / "x.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 40)
    c = db.ensure_conv(setup["books"], "ali", "ali")
    db.add_message(c["id"], "user", "eski savol")
    old = db.add_message(c["id"], "user", "[Mijoz rasm yubordi]")
    db.update_media(db.add_media(old, "https://x/1"), file="x.png")
    db.add_message(c["id"], "assistant", "javob")                         # bu rasmga javob berilgan
    new = db.add_message(c["id"], "user", "[Mijoz rasm yubordi]")
    db.update_media(db.add_media(new, "https://x/2"), file="x.png")
    db.add_message(c["id"], "user", "Борми?")
    ai.dm_queue.append(dm("ha"))
    run(a.reply(c["id"]))
    kinds = [b["type"] for m in ai.calls[0]["messages"] if isinstance(m["content"], list) for b in m["content"]]
    assert kinds.count("image") == 1


# --- AI jim payt lid ---
def test_phone_left_in_test_mode_becomes_lead_without_reply(setup):  # noqa: F811
    a, ig, db, tg = setup["agent"], setup["ig_books"], setup["db"], setup["tg"]
    acc = db.get_account(setup["books"])
    db.update_account(setup["books"], settings_yaml=(acc["settings_yaml"] or "") + "\ntest_rejimi:\n  yoqilgan: true\n  usernamelar: []\n")
    a.reload()

    async def go():
        await a.handle_webhook(msg_event(BOOKS_IG, "ali", "olaman 90 123 45 67", "m1"))
        await a.handle_webhook(msg_event(BOOKS_IG, "ali", "90 123 45 67", "m2"))
        await a.flush()
    run(go())
    assert [x["phone"] for x in db.list_leads()] == ["+998901234567"] and len(tg.sent) == 1
    assert ig.dms == [] and setup["ai"].calls == []


@pytest.mark.parametrize("texts,word", [(["Салом", "Нархи ?", "[Mijoz post yubordi]"], "KIRILL"), (["Salom", "narxi qancha"], "LOTIN"), (["[Mijoz rasm yubordi]"], None),
                                        (["Салом", "narxi qancha"], "LOTIN")])
def test_ai_is_told_which_alphabet_customer_uses(setup, texts, word):  # noqa: F811
    a, db = setup["agent"], setup["db"]
    c = db.ensure_conv(setup["books"], "ali", "ali")
    for t in texts:
        db.add_message(c["id"], "user", t)
    state = a._build_messages(c, [], None)[-1]["content"]
    assert (f"Mijoz {word}" in state) if word else ("KIRILL" not in state and "LOTIN" not in state)
