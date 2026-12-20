"""Bitta guruh, har xabar o'z topigida. Asosiy qoida: topic bilan nima bo'lsa ham lid yo'qolmaydi."""
import asyncio
import json

import httpx
import pytest

from app.db import DB
from app.telegram import TOPICS, Telegram
from tests.test_flow import BOOKS_IG, dm, msg_event, run, setup  # noqa: F401
from tests.test_panel import two  # noqa: F401


class Group:
    """Telegram serveri: forum guruh, topiclar va xatolar."""

    def __init__(self, forum=True, rights=True):
        self.forum, self.rights, self.threads, self.sent, self.calls, self.closed = forum, rights, {}, [], [], set()

    def __call__(self, request):
        method, body = request.url.path.rsplit("/", 1)[1], json.loads(request.content)
        self.calls.append(method)
        bad = lambda text, **p: httpx.Response(400, json={"ok": False, "description": f"Bad Request: {text}", "parameters": p})
        good = lambda result: httpx.Response(200, json={"ok": True, "result": result})
        if method == "getChat":
            return good({"id": body["chat_id"], "type": "supergroup", **({"is_forum": True} if self.forum else {})})
        if method == "createForumTopic":
            if not self.rights:
                return bad("not enough rights to create a topic")
            tid = 100 + self.calls.count("createForumTopic")
            self.threads[tid] = body["name"]
            return good({"message_thread_id": tid, "name": body["name"]})
        thread = body.get("message_thread_id")
        if thread and thread not in self.threads:
            return bad("message thread not found")
        if thread in self.closed:
            return bad("TOPIC_CLOSED")
        self.sent.append((self.threads.get(thread), body["text"]))
        return good({"message_id": len(self.sent)})


def bot(group, db=None):
    t = Telegram("TOKEN", "-100main")
    t.http = httpx.AsyncClient(transport=httpx.MockTransport(group))
    t.store = db or DB(":memory:")
    return t


def test_topics_are_created_once_and_messages_go_to_their_own():
    g, db = Group(), DB(":memory:")
    t = bot(g, db)

    async def go():
        await asyncio.gather(t.send("lid 1", topic="lid"), t.send("savol", topic="savol"))
        await t.send("umumiy")
    run(go())
    assert dict((m, n) for n, m in g.sent) == {"lid 1": TOPICS["lid"][0], "savol": TOPICS["savol"][0], "umumiy": None}
    assert len(g.threads) == len(TOPICS)
    run(bot(g, db).send("lid 2", topic="lid"))  # qayta ishga tushgandan keyin
    assert len(g.threads) == len(TOPICS) and g.sent[-1] == (TOPICS["lid"][0], "lid 2")


@pytest.mark.parametrize("group,word", [(Group(forum=False), "yoqilmagan"), (Group(rights=False), "admin")])
def test_message_still_arrives_when_topics_impossible(group, word):
    t = bot(group)
    assert run(t.send("lid 1", topic="lid")) and run(t.send("lid 2", topic="lid"))
    assert group.sent == [(None, "lid 1"), (None, "lid 2")]
    assert group.calls.count("getChat") == 1  # har xabarda qayta urinmaydi
    assert word in run(t.setup_topics())


def test_topics_appear_after_owner_fixes_the_group():
    g = Group(forum=False)
    t = bot(g)
    run(t.send("lid 1", topic="lid"))
    g.forum = True
    assert run(t.setup_topics()) == ""
    run(t.send("lid 2", topic="lid"))
    assert g.sent[-1] == (TOPICS["lid"][0], "lid 2")


def test_deleted_topic_is_recreated_and_closed_one_falls_back():
    g = Group()
    t = bot(g)
    run(t.send("lid 1", topic="lid"))
    g.threads = {k: v for k, v in g.threads.items() if v != TOPICS["lid"][0]}
    assert run(t.send("lid 2", topic="lid"))
    assert g.sent[-1] == (TOPICS["lid"][0], "lid 2") and len(g.threads) == len(TOPICS)
    g.closed = set(g.threads)
    assert run(t.send("lid 3", topic="lid")) and g.sent[-1] == (None, "lid 3")


def test_agent_routes_each_kind(setup):  # noqa: F811
    a, db, tg, ai = setup["agent"], setup["db"], setup["tg"], setup["ai"]
    profile = a.profiles[setup["books"]]
    conv = db.ensure_conv(setup["books"], "ali", "ali")
    run(a.send_lead(profile, {**conv, "phone": "+998901234567"}, {"phone": "+998901234567"}, "dm"))
    run(a.ask_owner(profile, "Manzil qayerda?", None, conv))
    run(a._handoff(profile, conv, "so'radi", "operator kerak"))
    run(a.alert(profile, "token", "ishlamayapti"))
    assert tg.topics_used == ["lid", "savol", "operator", "tizim"]


def test_unsent_lead_and_handoff_keep_their_topic_on_retry(setup):  # noqa: F811
    a, db, tg = setup["agent"], setup["db"], setup["tg"]
    db.add_lead(setup["books"], "x", "+998901234567", {}, "dm", tg_sent=False)
    db.add_outbox(setup["books"], "operator kerak", None)
    run(a.retry_unsent_leads())
    run(a.flush_outbox())
    assert tg.topics_used == ["lid", "operator"]


def test_command_is_answered_in_the_topic_it_was_asked(setup):  # noqa: F811
    a, tg = setup["agent"], setup["tg"]
    msg = {"message_id": 2, "text": "/holat", "chat": {"id": "-100main"}, "from": {"id": 5}, "message_thread_id": 77, "is_topic_message": True}
    run(a.handle_telegram_update({"message": msg}, set()))
    assert tg.threads_used[-1] == 77


def test_topics_created_when_bot_becomes_admin_only_in_known_group(setup):  # noqa: F811
    a, tg = setup["agent"], setup["tg"]
    upd = lambda chat, can: {"my_chat_member": {"chat": {"id": chat, "type": "supergroup"}, "from": {"id": 5},
                                                "new_chat_member": {"status": "administrator", "can_manage_topics": can}}}
    run(a.handle_telegram_update(upd("-100begona", True), set()))
    run(a.handle_telegram_update(upd("-100main", False), set()))
    assert tg.setups == []
    run(a.handle_telegram_update(upd("-100main", True), set()))
    assert tg.setups == ["-100main"]


def test_group_id_follows_upgrade_to_supergroup(setup):  # noqa: F811
    """Oddiy guruhda topic yoqilsa, Telegram guruhga yangi ID beradi."""
    a = setup["agent"]
    t = bot(Group())
    seen = []
    t.on_migrate = lambda old, new: seen.append((old, new))
    a.tg = t
    run(a.handle_telegram_update({"message": {"message_id": 1, "chat": {"id": "-100main"}, "migrate_to_chat_id": -100999}}, set()))
    assert t.resolve() == "-100999" and seen == [("-100main", "-100999")]


def test_panel_creates_topics_and_explains_problem(two, monkeypatch):  # noqa: F811
    main, client, _ = two
    g = Group(forum=False)
    monkeypatch.setattr(main.env, "telegram_bot_token", "TOKEN")
    monkeypatch.setattr(main.env, "telegram_chat_id", "-100main")
    monkeypatch.setattr(main.tg, "bot_token", "TOKEN")
    monkeypatch.setattr(main.tg, "default_chat_id", "-100main")
    monkeypatch.setattr(main.tg, "http", httpx.AsyncClient(transport=httpx.MockTransport(g)))
    assert "yoqilmagan" in client.post("/telegram/topiclar").text
    assert "yoqilmagan" in client.get("/ulanishlar").text  # sabab 3-qadamning o'zida ham turadi
    g.forum = True
    page = client.post("/telegram/topiclar").text
    assert "Topiclar tayyor" in page and all(name in page for name, *_ in TOPICS.values())
    main.db.kv_set("tg_bot_username", "SotuvBot")
    assert "admin=manage_topics" in client.get("/telegram/ulash", follow_redirects=False).headers["location"]


def test_button_finds_group_that_was_already_upgraded():
    """getChat eski ID'ga xatosiz javob beradi, ko'chgani faqat yozishga uringanda bilinadi (haqiqiy guruhda shunday bo'ldi)."""
    new = Group()

    def server(request):
        body = json.loads(request.content)
        if body["chat_id"] == "-100999":
            return new(request)
        if request.url.path.endswith("getChat"):
            return httpx.Response(200, json={"ok": True, "result": {"id": -5, "type": "group"}})
        return httpx.Response(400, json={"ok": False, "description": "Bad Request: group chat was upgraded to a supergroup chat",
                                         "parameters": {"migrate_to_chat_id": -100999}})
    t = bot(server)
    seen = []
    t.on_migrate = lambda old, to: seen.append((old, to))
    t2 = bot(server)  # xabar yuborilganda ham shu: lid yangi guruhning o'z topigiga tushadi
    assert run(t2.send("lid", topic="lid")) and new.sent == [(TOPICS["lid"][0], "lid")]
    assert run(t.setup_topics()) == "" and seen == [("-100main", "-100999")]
    assert len(t.topics()) == len(TOPICS) and t.resolve() == "-100999"
