"""Server: Instagram va Telegram webhooklari + boshqaruv paneli."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import re
import logging
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse

import yaml
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import catalog, leadcard, media, panel_view as view, scraper
from .ai import AI
from .control import ControlAgent
from .db import DB, conv_key, iso
from . import instagram as iglib
from .instagram import Instagram, verify_signature
from .jobs import Job, run_job
from .logic import Agent, extract_phone
from .market import PICKED, SITES, Market, SiteDown, offer_id, parse_link, problem, site_of
from .spend import Spend
from .settings import CONFIG_DIR, ROOT, default_settings_yaml, env, validate_yaml_dict
from . import telegram as tgfmt
from .telegram import Telegram

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# httpx so'rov manzillarini (ichida Telegram bot tokeni bor) jurnalga yozmasin
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)
log = logging.getLogger("main")

db = DB(env.db_path)

# Paneldagi «Ulanishlar» sahifasida kiritilgan kalitlar .env'dagidan ustun turadi
RUNTIME_KEYS = ("anthropic_api_key", "telegram_bot_token", "telegram_chat_id", "telegram_admin_ids", "ig_app_id",
                "ig_app_secret", "ig_config_id", "ig_verify_token", "public_url", "telegram_webhook_secret", "shox_api_key", "ziyo_api_key", "went_api_key")
for _key in RUNTIME_KEYS:
    if db.kv_get(f"cfg:{_key}"):
        setattr(env, _key, db.kv_get(f"cfg:{_key}"))
for _key in ("ig_verify_token", "telegram_webhook_secret"):  # maxfiy so'zlarni o'zimiz yaratamiz
    if not getattr(env, _key):
        setattr(env, _key, secrets.token_urlsafe(18))
        db.kv_set(f"cfg:{_key}", getattr(env, _key))
env.public_url = (env.public_url or "").rstrip("/")

tg = Telegram(env.telegram_bot_token, env.telegram_chat_id)
tg.store = db
tgfmt.PANEL_URL = env.public_url
spend = Spend(db)


def make_ai() -> AI | None:
    if not env.anthropic_api_key:
        return None
    new = AI(env.anthropic_api_key, env.claude_model, env.claude_effort, env.claude_model_light)
    new.on_usage = spend.note
    return new


ai = make_ai()


_ig_clients: dict[tuple[str, str], Instagram] = {}


def make_ig(account: dict) -> Instagram:
    """Profil uchun Instagram klienti (bir xil token+ID uchun qayta ishlatiladi)."""
    key = (account.get("ig_token") or "", account.get("ig_user_id") or "me")
    if key not in _ig_clients:
        _ig_clients[key] = Instagram(key[0], key[1], env.ig_api_version)
    return _ig_clients[key]


def bootstrap() -> None:
    """Birinchi ishga tushish: Morechat'dan ko'chirilgan ma'lumotlar bilan boshlang'ich profil va katalog."""
    if db.list_accounts():
        return
    business = (CONFIG_DIR / "biznes.md").read_text(encoding="utf-8") if (CONFIG_DIR / "biznes.md").exists() else ""
    acc_id = db.add_account(
        name="Kitoblar", ig_user_id=env.ig_user_id or None, ig_username=env.ig_username or "ilmbooks.uz",
        ig_token=env.ig_access_token, tg_chat_id="", categories="Kitoblar, Dekor, Diniy buyumlar",
        business_text=business, active=1,
        settings_yaml=default_settings_yaml().replace('ism: "do\'kon menejeri"', 'ism: "ilm books menejeri"'),
    )
    seed_csv = CONFIG_DIR / "katalog_boshlangich.csv"
    if seed_csv.exists():
        catalog.import_csv(db, seed_csv.read_text(encoding="utf-8"), source="morechat")
    faq_path = CONFIG_DIR / "faq.yaml"
    if faq_path.exists():
        for item in yaml.safe_load(faq_path.read_text(encoding="utf-8")) or []:
            if isinstance(item, dict) and item.get("savol") and item.get("javob"):
                db.add_memory(item["savol"], item["javob"], acc_id, None, "morechat")
    gaps_path = CONFIG_DIR / "javobsiz_savollar.txt"
    if gaps_path.exists():
        for line in gaps_path.read_text(encoding="utf-8").splitlines():
            db.add_gap(acc_id, line)
    db.log("tizim", "Boshlang'ich profil «Kitoblar» va Morechat ma'lumotlari yuklandi", acc_id)


bootstrap()
agent = Agent(db, tg, ai, make_ig, env.reply_debounce_seconds)
agent.media_dir = Path(env.db_path).resolve().parent / "media"
agent.spend = spend
market = Market(db, lambda key: getattr(env, f"{key}_api_key"))
agent.market = market
control = ControlAgent(db, agent, tg, telegram_chat=lambda: env.telegram_chat_id)


def _on_tg_migrate(old: str, new: str) -> None:
    """Telegram guruh supergroup'ga aylandi — yangi ID'ni saqlaymiz."""
    db.rename_tg_chat(old, new)
    db.kv_set(f"tg_migrate:{old}", new)
    if env.telegram_chat_id == old:
        env.telegram_chat_id = tg.default_chat_id = new
        db.kv_set("cfg:telegram_chat_id", new)
    chats = json.loads(db.kv_get("tg_chats", "{}") or "{}")
    if old in chats:
        chats[new] = chats.pop(old)
        db.kv_set("tg_chats", json.dumps(chats, ensure_ascii=False))
    agent.reload()


tg.on_migrate = _on_tg_migrate
tg.plan = agent.topic_plan
agent.on_main_chat = lambda chat_id: setattr(env, "telegram_chat_id", chat_id)
if env.telegram_chat_id and db.kv_get(f"tg_migrate:{env.telegram_chat_id}"):
    tg.migrations[env.telegram_chat_id] = db.kv_get(f"tg_migrate:{env.telegram_chat_id}")
templates = Jinja2Templates(directory=str(ROOT / "app" / "templates"))
# CSS/JS o'zgarganda brauzer eski nusxani ko'rsatmasligi uchun: fayl o'zgargan vaqti havolaga qo'shiladi
STATIC_DIR = ROOT / "app" / "static"
templates.env.globals["asset_v"] = max((int(p.stat().st_mtime) for p in STATIC_DIR.glob("app.*")), default=0)


def apply_runtime_config() -> None:
    """Kalitlar o'zgarganda AI va Telegram klientlarini yangilaydi."""
    global ai
    ai = make_ai()
    agent.ai = ai
    agent.reset_ai_backoff()
    tg.bot_token = env.telegram_bot_token
    tg.default_chat_id = env.telegram_chat_id
    tgfmt.PANEL_URL = env.public_url
templates.env.globals["ai_state"] = agent.ai_state
templates.env.filters.update(vaqt=view.local_time, qachon=view.ago, gacha=view.until, rang=view.color, qisqa=view.preview, toifa=view.category)


async def _refresh_tokens() -> None:
    if await agent.refresh_tokens():
        agent.reload()


async def _sync_catalog() -> None:
    url = db.kv_get("catalog_url", env.catalog_csv_url)
    if url:
        await catalog.sync_from_url(db, url)


async def _sync_sites() -> None:
    for site in _sites():
        await _run_site_import(site["url"], site.get("category", ""), site.get("max", 300), site.get("mapping", ""))


MINUTE, HOUR = 60, 3600
JOBS = [
    Job("postlar", 6 * HOUR, agent.refresh_posts),
    Job("tokenlar", 24 * HOUR, _refresh_tokens),
    Job("katalog", max(env.catalog_sync_minutes, 5) * MINUTE, _sync_catalog),
    Job("saytlar", max(env.site_sync_hours, 1) * HOUR, _sync_sites, delay=30 * MINUTE),
    Job("CPA narxlari", max(env.site_sync_hours, 1) * HOUR, market.refresh, delay=20 * MINUTE),
    Job("javobsiz dialoglar", MINUTE, agent.retry_replies, delay=10),
    Job("javobsiz kommentlar", MINUTE, agent.retry_comments, delay=10),
    Job("yuklanmagan rasmlar", MINUTE, agent.retry_media, delay=15),
    Job("eslatmalar", MINUTE, agent.run_followups),
    Job("yuborilmagan lidlar", MINUTE, agent.retry_unsent_leads),
    Job("lid xabarlari holati", 10, agent.refresh_lead_cards, delay=5),
    Job("yuborilmagan xabarlar", MINUTE, agent.flush_outbox),
    Job("keyinroq savollari", MINUTE, agent.send_due_reminders),
]


async def _telegram_poller() -> None:
    """Server manzili (PUBLIC_URL) bo'lmasa — Telegram'dan xabarlarni o'zimiz so'rab turamiz (kompyuterda ham ishlaydi)."""
    offset, webhook_cleared_for = 0, ""
    while True:
        try:
            if env.public_url or not env.telegram_bot_token:
                await asyncio.sleep(5)
                continue
            if webhook_cleared_for != env.telegram_bot_token:
                await tg.delete_webhook()  # getUpdates webhook bilan birga ishlamaydi
                webhook_cleared_for = env.telegram_bot_token
            for upd in await tg.get_updates(offset, timeout=25):
                offset = max(offset, upd.get("update_id", 0) + 1)
                _remember_tg_chat(upd)
                await agent.handle_telegram_update(upd, env.admin_ids())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Telegram polling xatosi")
            await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(_: FastAPI):
    if agent.ai is None:
        log.warning("Claude kaliti berilmagan — agent javob bermaydi (panel → Ulanishlar)")
    if not env.ig_app_secret:
        log.warning("IG_APP_SECRET berilmagan — webhook imzosi tekshirilmaydi (faqat sinov uchun!)")
    if not env.admin_password:
        log.warning("ADMIN_PASSWORD berilmagan — panelga kirib bo'lmaydi")
    if env.public_url and env.telegram_webhook_secret and env.telegram_bot_token:
        try:
            res = await tg.set_webhook(f"{env.public_url}/telegram/webhook", env.telegram_webhook_secret)
            log.info("Telegram webhook: %s", res.get("description") or res)
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram webhookni o'rnatib bo'lmadi: %s", e)
    status = json.loads(db.kv_get("import_status", "{}") or "{}")
    if status.get("holat") == "ishlayapti":  # server import paytida qayta ishga tushgan
        db.kv_set("import_status", json.dumps({**status, "holat": "to'xtadi"}, ensure_ascii=False))
    import os
    tasks = [] if os.getenv("AGENT_NO_BACKGROUND") == "1" else [asyncio.create_task(_telegram_poller()),
                                                                  *(asyncio.create_task(run_job(job)) for job in JOBS)]
    yield
    for task in tasks:
        task.cancel()
    with suppress(asyncio.TimeoutError):  # yozilayotgan javoblar yarmida uzilmasin
        await asyncio.wait_for(agent.flush(), timeout=15)


app = FastAPI(title="Sotuv agenti", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

_PUBLIC_PATHS = ("/webhook", "/telegram/webhook", "/health")


@app.middleware("http")
async def same_origin_only(request: Request, call_next):
    """Panel formalarini begona saytdan yuborishni (CSRF) bloklaydi."""
    if request.method == "POST" and not request.url.path.startswith(_PUBLIC_PATHS):
        origin = request.headers.get("origin") or request.headers.get("referer")
        if origin and urlparse(origin).netloc != request.url.netloc:
            return PlainTextResponse("Ruxsat yo'q", status_code=403)
    return await call_next(request)


# ===================== Webhooklar =====================
@app.get("/webhook")
async def webhook_verify(request: Request):
    q = request.query_params
    if env.ig_verify_token and q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == env.ig_verify_token:
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(403, "verify token mos emas")


@app.post("/webhook")
async def webhook_receive(request: Request):
    body = await request.body()
    if not verify_signature(env.ig_app_secret, body, request.headers.get("x-hub-signature-256")):
        raise HTTPException(401, "imzo noto'g'ri")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        raise HTTPException(400, "JSON emas")
    agent.spawn(agent.handle_webhook(payload))
    return {"ok": True}


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    if not env.telegram_webhook_secret or request.headers.get("x-telegram-bot-api-secret-token") != env.telegram_webhook_secret:
        raise HTTPException(401)
    update = await request.json()
    _remember_tg_chat(update)
    agent.spawn(agent.handle_telegram_update(update, env.admin_ids()))
    return {"ok": True}


@app.get("/health")
async def health():
    return {"ok": True, "ai": agent.ai is not None, "ai_ok": agent.ai is not None and not agent.ai.problem,
            "profillar": len(agent.profiles)}


# Ochiq sahifalar: Meta ilovani Live qilish va App Review uchun Privacy Policy va Data Deletion manzillarini so'raydi
@app.get("/privacy")
async def privacy_page(request: Request):
    return templates.TemplateResponse(request, "legal.html", {
        "page": "privacy", "business": env.business_name, "email": env.contact_email,
        "base_url": env.public_url or str(request.base_url).rstrip("/")})


@app.get("/data-deletion")
async def data_deletion_page(request: Request):
    return templates.TemplateResponse(request, "legal.html", {
        "page": "deletion", "business": env.business_name, "email": env.contact_email,
        "base_url": env.public_url or str(request.base_url).rstrip("/")})


# ===================== Panel =====================
SESSION_COOKIE = "sotuv_agent"


def _session_token() -> str:
    return hmac.new(env.admin_password.encode(), b"panel-session-v1", hashlib.sha256).hexdigest()


LOGIN_MAX_FAILS, LOGIN_WINDOW = 10, 600  # bitta manzildan 10 daqiqada shuncha xato paroldan keyin kutish kerak
login_guard: dict[str, list[float]] = {}


def _client_ip(request: Request) -> str:
    """Kiruvchining haqiqiy manzili. Noma'lum bo'lsa — "": proksi ortida hamma bitta manzil bo'lib ko'rinadi,
    uni bloklash egasini ham to'sib qo'yardi."""
    forwarded = request.headers.get("cf-connecting-ip", "").strip()
    if forwarded:
        return forwarded[:64]
    host = request.client.host if request.client else ""
    try:
        return "" if ipaddress.ip_address(host).is_private else host
    except ValueError:
        return host


def _is_https(request: Request) -> bool:
    """SSL odatda nginx yoki Cloudflare'da tugaydi, ilovaga so'rov oddiy http bo'lib keladi."""
    return (request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
            or env.public_url == f"https://{request.url.netloc}")


def _login_blocked(request: Request) -> bool:
    ip = _client_ip(request)
    if not ip:
        return False
    recent = [t for t in login_guard.get(ip, []) if time.monotonic() - t < LOGIN_WINDOW]
    if recent:
        login_guard[ip] = recent
    else:
        login_guard.pop(ip, None)
    return len(recent) >= LOGIN_MAX_FAILS


def _check_password(request: Request, password: str) -> bool:
    """Parolni tekshiradi; ko'p xato qilingan manzil vaqtincha bloklanadi (kirib turgan egasiga ta'sir qilmaydi)."""
    if not env.admin_password or _login_blocked(request):
        return False
    if hmac.compare_digest(password.encode(), env.admin_password.encode()):
        return True
    if ip := _client_ip(request):
        if len(login_guard) > 5000:  # soxta manzillar xotirani to'ldirmasin
            login_guard.clear()
        login_guard.setdefault(ip, []).append(time.monotonic())
    return False


def is_logged_in(request: Request) -> bool:
    if not env.admin_password:
        return False
    token = request.cookies.get(SESSION_COOKIE, "")
    if token and hmac.compare_digest(token, _session_token()):
        return True
    header = request.headers.get("authorization", "")
    if header.startswith("Basic "):  # skriptlar va testlar uchun
        try:
            password = base64.b64decode(header[6:]).decode().split(":", 1)[1]
        except Exception:  # noqa: BLE001
            return False
        return _check_password(request, password)
    return False


def admin(request: Request) -> str:
    if not is_logged_in(request):
        path = request.scope.get("raw_path", b"").decode("latin-1").split("?")[0] if request.method == "GET" else ""
        raise HTTPException(303, "Kirish kerak", headers={"Location": _login_url(path)})
    return "admin"


def _inner_path(path: str) -> str:
    """Faqat shu panelning o'z sahifasi: begona saytga yo'naltirib yuborib bo'lmasin."""
    return path if re.fullmatch(r"/(?![/\\])[\w\-./%:~]*", path or "") else "/"


def _login_url(path: str, **params) -> str:
    """Kirgandan keyin aynan so'ralgan sahifa ochiladi (Telegram'dagi «Panelda ochish»)."""
    if _inner_path(path) != "/":
        params["keyin"] = path
    return "/kirish" + (f"?{urlencode(params)}" if params else "")


@app.get("/kirish")
async def login_page(request: Request, xato: str = "", keyin: str = ""):
    return templates.TemplateResponse(request, "login.html", {"xato": xato, "no_password": not env.admin_password,
                                                              "blocked": _login_blocked(request), "keyin": _inner_path(keyin)})


@app.post("/kirish")
async def login(request: Request, parol: str = Form(""), keyin: str = Form("")):
    if _check_password(request, parol):
        resp = Response(status_code=303, headers={"Location": _inner_path(keyin)})
        resp.set_cookie(SESSION_COOKIE, _session_token(), httponly=True, samesite="lax", max_age=60 * 60 * 24 * 30,
                        secure=_is_https(request))
        return resp
    return Response(status_code=303, headers={"Location": _login_url(keyin, xato=1)})


@app.get("/chiqish")
async def logout():
    resp = RedirectResponse("/kirish", 303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp


def setup_status() -> dict:
    """Ishga tushirish uchun nimalar tayyor."""
    accounts = db.list_accounts()
    connected = [a for a in accounts if a.get("ig_user_id") and a.get("ig_token")]
    return {
        "claude": agent.ai is not None,
        "claude_problem": agent.ai.problem if agent.ai else "",
        "telegram_bot": bool(env.telegram_bot_token),
        "telegram_group": bool(env.telegram_chat_id),
        "instagram_app": bool(env.ig_app_id and env.ig_app_secret),
        "public_url": bool(env.public_url),
        "profiles_total": len(accounts),
        "profiles_connected": len(connected),
    }


PROFILE_COOKIE = "profil"


def current_profile(request: Request, wanted: int = 0) -> dict | None:
    """Panelda tanlangan Instagram profili: havoladagi (wanted) → oxirgi tanlangan → birinchi ulangan."""
    accounts = db.list_accounts()
    by_id = {a["id"]: a for a in accounts}
    for pid in (wanted, _opt_int(request.cookies.get(PROFILE_COOKIE))):
        if pid in by_id:
            return by_id[pid]
    return next((a for a in accounts if a.get("ig_token")), accounts[0] if accounts else None)


def render(request: Request, name: str, cur: dict | None = None, **ctx):
    """cur — sahifa qaysi profilga tegishli. Suhbatlar faqat shu profilniki bo'ladi va tanlov eslab qolinadi."""
    cur = cur or current_profile(request)
    resp = templates.TemplateResponse(request, name, {
        "ok": request.query_params.get("ok", ""), "xato": request.query_params.get("xato", ""),  # back() yozuvi har sahifada chiqadi
        "page": name, "accounts": db.list_accounts(), "setup": setup_status(), "cur": cur, "attention": db.attention(), **ctx})
    if cur and request.cookies.get(PROFILE_COOKIE) != str(cur["id"]):
        resp.set_cookie(PROFILE_COOKIE, str(cur["id"]), httponly=True, samesite="lax", max_age=60 * 60 * 24 * 365, secure=_is_https(request))
    return resp


def back(url: str, xato: str | None = None, ok: str | None = None) -> RedirectResponse:
    url, _, fragment = url.partition("#")  # xabar #bo'lim dan OLDIN turishi kerak, aks holda yo'qoladi
    sep = "&" if "?" in url else "?"
    if xato:
        url += f"{sep}xato={quote(xato[:300])}"
    elif ok:
        url += f"{sep}ok={quote(ok[:300])}"
    return RedirectResponse(url + (f"#{fragment}" if fragment else ""), 303)


def _opt_int(value: str | None) -> int | None:
    return int(value) if value and value.strip().isdigit() else None


@app.get("/")
async def dashboard(request: Request, _: str = Depends(admin)):
    stats = db.stats()
    for s_ in stats:
        prof = agent.profiles.get(s_["account"]["id"])
        s_["products"] = len(agent.products_for(prof)) if prof else 0
    totals = {k: sum(x[k] for x in stats) for k in ("dialoglar", "lidlar", "kommentlar", "javobsiz")}
    return render(request, "dashboard.html", stats=stats, totals=totals, leads=db.list_leads(8), events=db.events(12),
                  sales=db.lead_stats(30),
                  product_count=len(db.list_products()))


# --- Ulanishlar (kalitlar paneldan) ---
def _mask(value: str) -> str:
    return (value[:4] + "•••" + value[-4:]) if value and len(value) > 10 else ("•••" if value else "")


def _remember_tg_chat(update: dict) -> None:
    """Bot qo'shilgan guruhlarni eslab qolamiz — panelda tanlash uchun."""
    msg = update.get("message") or update.get("my_chat_member") or (update.get("callback_query") or {}).get("message") or {}
    chat = msg.get("chat") or {}
    if chat.get("type") in ("group", "supergroup"):
        chats = json.loads(db.kv_get("tg_chats", "{}") or "{}")
        chats[str(chat["id"])] = chat.get("title") or str(chat["id"])
        db.kv_set("tg_chats", json.dumps(chats, ensure_ascii=False))


@app.get("/ulanishlar")
async def connections(request: Request, _: str = Depends(admin), xato: str = "", ok: str = ""):
    return render(request, "connections.html", xato=xato, ok=ok, env=env, mask=_mask, kredit=spend.summary(), bot_username=db.kv_get("tg_bot_username"),
                  topics=tgfmt.TOPICS, topic_names={f"p{a['id']}": tgfmt.profile_topic(a) for a in db.list_accounts()},
                  topics_ready=bool(env.telegram_chat_id) and all(k in tg.topics() for k in agent.topic_plan(env.telegram_chat_id)),
                  tg_rows=_tg_rows(),
                  topics_problem=tg.topic_problems.get(tg.resolve()), savol_topigi=tg.topic_link("savol"), cpa_sites=SITES.values(), cpa_key=market.api_key,
                  tg_chats=json.loads(db.kv_get("tg_chats", "{}") or "{}"),
                  webhook_url=f"{env.public_url}/webhook" if env.public_url else "",
                  callback_url=f"{env.public_url}/instagram/callback" if env.public_url else "")


@app.post("/ulanishlar")
async def connections_save(request: Request, _: str = Depends(admin)):
    form = await request.form()
    changed = []
    for key in RUNTIME_KEYS:
        if key not in form:
            continue
        value = str(form.get(key) or "").strip()
        if not value and key in ("anthropic_api_key", "telegram_bot_token", "ig_app_secret", "shox_api_key", "ziyo_api_key", "went_api_key"):
            continue  # maxfiy maydon bo'sh qoldirilsa — eskisi saqlanadi
        if key == "public_url":
            value = value.rstrip("/")
            if value and not value.startswith("http"):
                value = "https://" + value
        db.kv_set(f"cfg:{key}", value)
        setattr(env, key, value)
        changed.append(key)
    apply_runtime_config()
    note = ""
    if "telegram_bot_token" in changed and env.telegram_bot_token:
        me = await tg.get_me()
        if me.get("username"):
            db.kv_set("tg_bot_username", me["username"])
            note += f" Bot: @{me['username']}."
        else:
            note += " Bot token noto'g'ri ko'rinadi."
    if "telegram_bot_token" in changed or "public_url" in changed:
        if env.public_url and env.telegram_bot_token:
            res = await tg.set_webhook(f"{env.public_url}/telegram/webhook", env.telegram_webhook_secret)
            note = " Telegram javoblari ulandi." if res.get("ok") else f" Telegram webhook: {res.get('description')}"
    return back("/ulanishlar", ok="Saqlandi." + note)


@app.get("/telegram/ulash")
async def telegram_connect(profil: int = 0, _: str = Depends(admin)):
    """Botni guruhga bitta havola bilan qo'shish: guruh tanlanadi va o'zi ulanadi (/start bind_...)."""
    if not env.telegram_bot_token:
        return back("/ulanishlar#telegram", xato="Avval Telegram bot tokenini kiriting.")
    bot = db.kv_get("tg_bot_username")
    if not bot:
        bot = (await tg.get_me()).get("username", "")
        if not bot:
            return back("/ulanishlar#telegram", xato="Bot token ishlamayapti — @BotFather'dan qayta oling.")
        db.kv_set("tg_bot_username", bot)
    code = "bind_" + secrets.token_urlsafe(9).replace("-", "x").replace("_", "y")
    db.kv_set(f"tg_bind:{code}", str(profil) if profil else "main")
    return RedirectResponse(f"https://t.me/{bot}?startgroup={code}&admin=manage_topics", 303)


@app.post("/telegram/topiclar")
async def telegram_topics(_: str = Depends(admin)):
    """Asosiy guruhda topiclarni ochadi yoki nima yetishmayotganini aytadi."""
    problem = await tg.setup_topics(env.telegram_chat_id)
    if problem:
        return back("/ulanishlar#telegram", xato=problem)
    return back("/ulanishlar#telegram", ok="Topiclar tayyor. Endi har xabar o'z topigiga tushadi.")


def _tg_rows() -> list[dict]:
    """Har profil qaysi guruh va topicka biriktirilgani (Ulanishlar sahifasi)."""
    accounts = db.list_accounts()
    chat = {a["id"]: tg.resolve(a.get("tg_chat_id")) for a in accounts}
    return [{"id": a["id"], "name": a["name"], "choice": agent.topic_choice(a), "own_group": chat[a["id"]] != tg.resolve(),
             "options": [f"p{b['id']}" for b in accounts if chat[b["id"]] == chat[a["id"]]],
             "ready": all(k in tg.topics(chat[a["id"]]) for k in agent.topic_plan(chat[a["id"]])),
             "problem": tg.topic_problems.get(chat[a["id"]], "")} for a in accounts]


@app.post("/telegram/biriktir")
async def telegram_attach(request: Request, _: str = Depends(admin)):
    """Profillarni topiclarga biriktiradi va yetishmayotgan topiclarni ochadi."""
    form = await request.form()
    for row in _tg_rows():
        if str(form.get("asosiyga") or "") == str(row["id"]):
            db.update_account(row["id"], tg_chat_id="", tg_topic="")
            continue
        choice = form.get(f"topic_{row['id']}")
        if choice in ("tur", *row["options"]):
            standard = agent.topic_choice({**db.get_account(row["id"]), "tg_topic": ""})
            db.update_account(row["id"], tg_topic="" if choice == standard else choice)
    agent.reload()
    problems = []
    for chat in dict.fromkeys(tg.resolve(a.get("tg_chat_id")) for a in db.list_accounts()):
        if problem := await tg.setup_topics(chat):
            problems.append(problem)
    if problems:
        return back("/ulanishlar#telegram", xato="Saqlandi, lekin topic ochilmadi. " + problems[0])
    return back("/ulanishlar#telegram", ok="Profillar topiclarga biriktirildi.")


@app.post("/telegram/savol-topigi")
async def telegram_question_topic(havola: str = Form(""), _: str = Depends(admin)):
    """Javobsiz savollar egasi o'zi ochgan topicga tushsin."""
    if not tg.use_topic("savol", havola):
        return back("/ulanishlar#telegram", xato="Havola asosiy guruhdagi topicniki emas. Telegram'da topicni ochib, «Copy link» orqali havolasini oling.")
    return back("/ulanishlar#telegram", ok="Javobsiz savollar endi shu topicga tushadi.")


@app.post("/telegram/namuna")
async def telegram_samples(_: str = Depends(admin)):
    """Guruhga namuna xabarlar (tugmalari ishlaydi, lekin hech narsani o'zgartirmaydi)."""
    if not (env.telegram_bot_token and env.telegram_chat_id):
        return back("/ulanishlar#telegram", xato="Avval bot va guruhni ulang.")
    acc = (db.list_accounts() or [{"name": "Kitoblar", "ig_username": "ilmbooks.uz"}])[0]
    conv = {"id": "namuna", "username": "namuna_mijoz", "name": "Malika"}

    def demo(a: str, b: str):
        return [[(a, "demo:1"), (b, "demo:2")]]

    problem = await tg.setup_topics(env.telegram_chat_id)
    ok, sample = 0, "https://shoxmarket.uz/product/27"
    ok += bool(await tg.send("🧪 <b>Namuna xabarlar</b> — guruhda nima kelishini ko'rsatadi. Tugmalarni bosib ko'ring.", env.telegram_chat_id))
    ok += bool(await tg.send(tgfmt.lead_message(None, "+998901234567", "Malika", "Saodat asri", sample, leadcard.CHATBOT),
                             env.telegram_chat_id, buttons=[[("Shoxmarket'ga yuborish", "demo:1")], [("Qo'lda kiritdim", "demo:2")]],
                             topic=agent.topic(acc, "lid"), preview=sample))
    ok += bool(await tg.send(tgfmt.gap_message(acc, conv, "Kitobning muqovasi qattiqmi?", None, 0, 1, iso()), env.telegram_chat_id,
                             buttons=demo("❌ Kerak emas", "⏰ Keyinroq"), topic=agent.topic(acc, "savol")))
    ok += bool(await tg.send(tgfmt.handoff_message(acc, conv, "Mijoz shikoyat qildi", "Boshqa nashr kelibdi"), env.telegram_chat_id,
                             buttons=demo("✅ Men gaplashdim", "🤖 AI davom etsin"), topic=agent.topic(acc, "operator")))
    ok += bool(await tg.send(tgfmt.moderation_message(acc, "namuna_mijoz", "haqoratli so'z", "HAQORAT", "yashirildi", None),
                             env.telegram_chat_id, buttons=demo("↩️ Qayta ochish", "🗑 O'chirish"), topic=agent.topic(acc, "izoh")))
    if ok < 5:
        return back("/ulanishlar#telegram", xato=f"{5 - ok} ta xabar ketmadi — bot guruhda adminmi?")
    hint = "" if env.public_url else " Tugmalar ishlashi uchun platforma ochiq turishi kerak (kompyuterda — server yoqiq bo'lsin)."
    return back("/ulanishlar#telegram", ok="Guruhga 5 ta namuna xabar yuborildi." + hint + (f" Topiclarga ajralmadi: {problem}" if problem else ""))


@app.post("/ulanishlar/kredit")
async def connections_credit(qoldiq: str = Form(""), _: str = Depends(admin)):
    raw = qoldiq.replace("$", "").replace(" ", "").replace("\u00a0", "").replace(",", ".")
    if not re.fullmatch(r"\d{1,6}(\.\d{1,4})?", raw):
        return back("/ulanishlar#claude", xato="Qoldiqni raqam bilan yozing, masalan 12.50")
    spend.set_balance(float(raw))
    return back("/ulanishlar#claude", ok=f"Qoldiq saqlandi: ${float(raw):.2f}. Bundan keyingi sarf o'zi ayriladi.")


@app.post("/ulanishlar/claude-test")
async def connections_claude_test(_: str = Depends(admin)):
    if agent.ai is None:
        return back("/ulanishlar", xato="Avval Claude kalitini kiriting.")
    try:
        # Fikrlash ham max_tokens'ga kiradi: 50 token fikrlashga ketib, matn bo'sh qolishi mumkin edi.
        r = await agent.ai.client.messages.create(model=agent.ai.model, max_tokens=2000,
                                                  output_config={"effort": "low"},
                                                  messages=[{"role": "user", "content": "Salom! Bir so'z bilan javob ber."}])
        agent.ai.note_usage(r)
        text = next((b.text for b in r.content if b.type == "text"), "")
        if not text:
            return back("/ulanishlar", xato=f"Claude javob qaytarmadi (stop_reason: {r.stop_reason})")
        return back("/ulanishlar", ok=f"Claude ishlayapti ({agent.ai.model}): {text[:60]}")
    except Exception as e:  # noqa: BLE001
        return back("/ulanishlar", xato=f"Claude ishlamadi: {str(e)[:250]}")


@app.post("/ulanishlar/telegram-guruhlar")
async def connections_tg_groups(_: str = Depends(admin)):
    """Bot qo'shilgan guruhlarni topadi (webhook o'rnatilmagan bo'lsa getUpdates orqali)."""
    if not env.telegram_bot_token:
        return back("/ulanishlar", xato="Avval Telegram bot tokenini kiriting.")
    chats = json.loads(db.kv_get("tg_chats", "{}") or "{}")
    try:
        r = await tg.http.get(f"{tg.base}/getUpdates", params={"allowed_updates": json.dumps(["message", "my_chat_member"])})
        data = r.json()
        for upd in data.get("result", []):
            _remember_tg_chat(upd)
        chats = json.loads(db.kv_get("tg_chats", "{}") or "{}")
        if not data.get("ok") and not chats:
            return back("/ulanishlar", xato=f"Telegram: {data.get('description')}. Botni guruhga qo'shib, guruhda xabar yozing.")
    except Exception as e:  # noqa: BLE001
        return back("/ulanishlar", xato=f"Telegram bilan aloqa yo'q: {e}")
    if not chats:
        return back("/ulanishlar", xato="Guruh topilmadi. Botni guruhga qo'shing, guruhda bitta xabar yozing va qayta bosing.")
    return back("/ulanishlar", ok=f"{len(chats)} ta guruh topildi — pastdan tanlang.")


@app.post("/ulanishlar/telegram-guruh")
async def connections_tg_pick(chat_id: str = Form(...), _: str = Depends(admin)):
    db.kv_set("cfg:telegram_chat_id", chat_id)
    env.telegram_chat_id = chat_id
    apply_runtime_config()
    problem = await tg.setup_topics(chat_id)
    ok = await tg.send("✅ Sotuv agenti shu guruhga ulandi. Lidlar va savollar shu yerga keladi.", chat_id)
    return back("/ulanishlar", ok=("Asosiy guruh tanlandi va test xabar yuborildi. " + (problem or "Topiclar tayyor.")) if ok else "Guruh tanlandi, lekin xabar ketmadi — bot guruhda adminmi?")


# --- Agentni sinash (Instagram'ga hech narsa ketmaydi) ---
def _sim_key(pid: int) -> str:
    return f"sinov:{pid}"


def _sim_load(pid: int) -> dict:
    try:
        return json.loads(db.kv_get(_sim_key(pid), "") or "{}") or {"chat": [], "state": {}}
    except json.JSONDecodeError:
        return {"chat": [], "state": {}}


@app.get("/sinash")
async def simulate_page(request: Request, _: str = Depends(admin), profil: int = 0, xato: str = ""):
    cur = current_profile(request, profil)
    if not cur:
        return back("/profillar", xato="Avval profil yarating.")
    prof = agent.profiles.get(cur["id"])
    if not prof:
        return back(f"/profil/{cur['id']}", xato="Bu profil o'chirilgan. Sinash uchun avval uni yoqing.")
    sim = _sim_load(prof.id)
    return render(request, "simulate.html", cur=cur, prof=prof, sim=sim, xato=xato, products=len(agent.products_for(prof)),
                  comment=json.loads(db.kv_get(f"sinov-komment:{prof.id}", "") or "{}"))


@app.post("/sinash/{pid}/yozish")
async def simulate_send(pid: int, matn: str = Form(""), _: str = Depends(admin)):
    prof = agent.profiles.get(pid)
    if not prof or not matn.strip():
        return RedirectResponse(f"/sinash?profil={pid}", 303)
    if agent.ai is None:
        return back(f"/sinash?profil={pid}", xato="Claude kaliti kiritilmagan — «Ulanishlar» sahifasida kiriting.")
    sim = _sim_load(pid)
    sim["chat"].append({"role": "user", "text": matn.strip()})
    out = await agent.simulate_dm(prof, sim["chat"], sim["state"])
    if out.get("error"):
        sim["chat"].pop()
        return back(f"/sinash?profil={pid}", xato=f"AI javob bermadi: {out['error']}")
    sim["chat"].append({"role": "assistant", "text": out["reply"], "events": out["events"], "info": out["info"]})
    db.kv_set(_sim_key(pid), json.dumps(sim, ensure_ascii=False))
    return RedirectResponse(f"/sinash?profil={pid}#oxiri", 303)


@app.post("/sinash/{pid}/komment")
async def simulate_comment(pid: int, matn: str = Form(""), _: str = Depends(admin)):
    prof = agent.profiles.get(pid)
    if not prof or not matn.strip():
        return RedirectResponse(f"/sinash?profil={pid}", 303)
    if agent.ai is None:
        return back(f"/sinash?profil={pid}", xato="Claude kaliti kiritilmagan — «Ulanishlar» sahifasida kiriting.")
    out = await agent.simulate_comment(prof, matn.strip())
    db.kv_set(f"sinov-komment:{pid}", json.dumps({"text": matn.strip(), **out}, ensure_ascii=False))
    return RedirectResponse(f"/sinash?profil={pid}#komment", 303)


@app.post("/sinash/{pid}/tozalash")
async def simulate_reset(pid: int, _: str = Depends(admin)):
    db.kv_set(_sim_key(pid), "")
    db.kv_set(f"sinov-komment:{pid}", "")
    return RedirectResponse(f"/sinash?profil={pid}", 303)


# --- Profillar ---
@app.get("/profillar")
async def profiles(request: Request, _: str = Depends(admin), xato: str = "", ok: str = ""):
    return render(request, "profiles.html", xato=xato, ok=ok,
                  sold={a["id"]: len(db.products_of(a)) for a in db.list_accounts()}, total=len(db.list_products()),
                  profiles=agent.profiles)


@app.post("/profillar/yangi")
async def profile_new(name: str = Form(...), ig_username: str = Form(""), categories: str = Form("*"), _: str = Depends(admin)):
    acc_id = db.add_account(name=name.strip(), ig_username=ig_username.strip().lstrip("@"), categories=categories.strip() or "*",
                            business_text="", settings_yaml=default_settings_yaml(), active=1)
    agent.reload()
    return back(f"/profil/{acc_id}", ok="Profil yaratildi. Instagram token va biznes matnini kiriting.")


@app.get("/profil/{acc_id}")
async def profile_page(acc_id: int, request: Request, _: str = Depends(admin), xato: str = "", ok: str = ""):
    acc = db.get_account(acc_id)
    if not acc:
        raise HTTPException(404)
    sold = {p["id"] for p in db.products_of(acc)}
    own = db.account_products(acc_id)
    groups_of: dict[str, list] = {}
    for p in db.list_products():  # «umumiy» — oqim yozilmasa ishlaydigan mahsulotning o'z oqimi
        mine = own.get(p["id"], {}).get("stream") or ""
        groups_of.setdefault(p["category"] or "Umumiy", []).append(
            {**p, "sold": p["id"] in sold, "own_stream": mine, "offer": offer_id(p), "ready": problem({**p, "stream": mine or p.get("stream")}) is None})
    token = acc.get("ig_token") or ""
    cfg = agent.profiles[acc_id].cfg if acc_id in agent.profiles else None
    from .settings import Config
    cfg = cfg or Config.from_yaml(acc.get("settings_yaml"))
    simple = [{"path": p_, "kind": k_, "label": l_, "group": g_, "value": cfg.get(p_)} for p_, k_, l_, g_ in SIMPLE_SETTINGS]
    groups: dict[str, list] = {}
    for item in simple:
        groups.setdefault(item["group"], []).append(item)
    history = json.loads(db.kv_get(f"tarix:{acc_id}", "") or "{}")
    return render(request, "profile.html", cur=acc, acc=acc, history=history, masked=(token[:6] + "…" + token[-4:]) if len(token) > 12 else "", simple=simple, groups=list(groups.items()),
                  product_groups=[(c, items, sum(p["sold"] for p in items)) for c, items in groups_of.items()],
                  sold=len(sold), total=sum(map(len, groups_of.values())), xato=xato, ok=ok,
                  posts=agent.profiles[acc_id].posts if acc_id in agent.profiles else [])


@app.post("/profil/{acc_id}")
async def profile_save(acc_id: int, name: str = Form(...), ig_username: str = Form(""), ig_user_id: str = Form(""),
                       ig_token: str = Form(""), tg_chat_id: str = Form(""),
                       business_text: str = Form(""), settings_yaml: str = Form(""), active: str = Form(""),
                       _: str = Depends(admin)):
    try:
        validate_yaml_dict(settings_yaml)
    except (yaml.YAMLError, ValueError) as e:
        return back(f"/profil/{acc_id}", xato=f"Sozlamalarda xato: {e}")
    fields = dict(name=name.strip(), ig_username=ig_username.strip().lstrip("@"), ig_user_id=ig_user_id.strip() or None,
                  tg_chat_id=tg_chat_id.strip(),
                  business_text=business_text.replace("\r\n", "\n"), settings_yaml=settings_yaml.replace("\r\n", "\n"),
                  active=1 if active else 0)
    if ig_token.strip():
        fields["ig_token"] = ig_token.strip()
    try:
        db.update_account(acc_id, **fields)
    except Exception as e:  # noqa: BLE001
        return back(f"/profil/{acc_id}", xato=f"Saqlanmadi: {e}")
    agent.reload()
    return back(f"/profil/{acc_id}", ok="Saqlandi")


@app.post("/profil/{acc_id}/mahsulotlar")
async def profile_products(acc_id: int, request: Request, _: str = Depends(admin)):
    """Profil sotadigan mahsulotlar va shu profilning CPA oqimlari."""
    if not db.get_account(acc_id):
        raise HTTPException(404)
    form = await request.form(max_fields=20_000)  # har mahsulotga 3 tagacha maydon, odatdagi chegara 1000

    def ids(name: str) -> set[int]:
        return {int(v) for v in form.getlist(name) if str(v).isdigit()}

    streams = {int(k[5:]): str(v) for k, v in form.items() if k.startswith("oqim_") and k[5:].isdigit()}
    db.set_account_products(acc_id, ids("korindi"), ids("tanlandi"), streams)
    agent.reload()
    return back(f"/profil/{acc_id}#mahsulotlar", ok=f"Saqlandi: bu profil {len(db.products_of(db.get_account(acc_id)))} ta mahsulot sotadi")


# --- «Instagram bilan ulash» (bir bosishda, Morechat'dagidek) ---
def _redirect_uri() -> str:
    return f"{env.public_url}/instagram/callback"


@app.get("/instagram/ulash")
async def instagram_connect(profil: int = 0, _: str = Depends(admin)):
    missing = [name for name, val in (("Meta App ID", env.ig_app_id), ("Meta App secret", env.ig_app_secret),
                                      ("Server manzili", env.public_url)) if not val]
    if missing:
        return back("/ulanishlar#instagram", xato=f"Instagram'ni ulash uchun kiritilmagan: {', '.join(missing)}. "
                                                   "Shu sahifadagi Instagram bo'limida to'ldiring.")
    state = secrets.token_urlsafe(24)
    db.kv_set(f"oauth:{state}", json.dumps({"profil": profil, "at": iso(), "unified": bool(env.ig_config_id)}))
    if env.ig_config_id:  # yangi Meta ilovalari: Facebook orqali (Unified login)
        return RedirectResponse(iglib.oauth_url_unified(env.ig_app_id, env.ig_config_id, _redirect_uri(), state,
                                                        env.ig_api_version), 303)
    return RedirectResponse(iglib.oauth_url(env.ig_app_id, _redirect_uri(), state), 303)


async def _connect_ig_account(ig_id: str, username: str, token: str, prefer_profile: int | None) -> int:
    """Instagram akkauntni profilga yozadi: ID yoki username mos profil → tanlangan profil → yangi profil."""
    existing = db.account_by_ig(ig_id, include_inactive=True)
    if not existing and username:
        existing = next((a for a in db.list_accounts() if (a.get("ig_username") or "").lower() == username.lower()
                         and not a.get("ig_user_id")), None)
    if not existing and prefer_profile:
        cand = db.get_account(prefer_profile)
        existing = cand if cand and not cand.get("ig_user_id") else None
    fields = dict(ig_user_id=ig_id, ig_username=username, ig_token=token, active=1)
    if existing:
        db.update_account(existing["id"], **fields)
        acc_id = existing["id"]
    else:
        acc_id = db.add_account(name=username or "Yangi profil", categories="*", business_text="",
                                settings_yaml=default_settings_yaml(), **fields)
    db.kv_set(f"token_refreshed:{acc_id}", iso())
    db.log("tizim", f"Instagram ulandi: @{username}", acc_id)
    return acc_id


@app.get("/instagram/callback")
async def instagram_callback(code: str = "", state: str = "", error_description: str = "", _: str = Depends(admin)):
    saved = db.kv_get(f"oauth:{state}") if state else ""
    if not saved:
        return back("/profillar", xato="Ulash havolasi eskirgan — qaytadan «Instagram bilan ulash» ni bosing.")
    db.kv_set(f"oauth:{state}", "")
    info = json.loads(saved)
    target = f"/profil/{info['profil']}" if info.get("profil") else "/profillar"
    if not code:
        return back(target, xato=f"Instagram ruxsat bermadi: {error_description or 'bekor qilindi'}")
    if info.get("unified"):
        try:
            tok = await iglib.exchange_code_unified(env.ig_app_id, env.ig_app_secret.split(",")[0].strip(), _redirect_uri(),
                                                    code, env.ig_api_version)
            probe = Instagram(tok["access_token"], "me", env.ig_api_version)
            accounts = await probe.assigned_accounts()
        except Exception as e:  # noqa: BLE001
            return back(target, xato=f"Facebook orqali ulanmadi: {e}")
        if not accounts:
            return back(target, xato="Hech qanday Instagram akkaunt tanlanmadi — oynada Instagram akkauntlarni belgilang.")
        ids = [await _connect_ig_account(a["id"], a.get("username") or "", tok["access_token"],
                                         info.get("profil") if len(accounts) == 1 else None) for a in accounts]
        agent.reload()
        notes = []
        for acc_id in ids:
            prof = agent.profiles.get(acc_id)
            if prof:
                res = await prof.ig.subscribe_webhooks()
                if isinstance(res, dict) and res.get("success") is False:
                    notes.append(f"@{prof.username}: obuna Meta panelida")
                await agent.refresh_posts(prof)
        names = ", ".join("@" + (a.get("username") or a["id"]) for a in accounts)
        return back(f"/profil/{ids[0]}" if len(ids) == 1 else "/profillar",
                    ok=f"Ulandi: {names}. Har bir profilning mahsulotlari va biznes matnini tekshiring.")
    try:
        code = code.split("#")[0]  # Instagram kod oxiriga "#_" qo'shadi
        token = await iglib.exchange_code(env.ig_app_id, env.ig_app_secret.split(",")[0].strip(), _redirect_uri(), code)
        probe = Instagram(token["access_token"], "me", env.ig_api_version)
        me = await probe.me()
        await probe.aclose()
        ig_id = str(me.get("user_id") or token.get("user_id"))
        username = me.get("username") or ""
    except Exception as e:  # noqa: BLE001
        return back(target, xato=f"Instagram bilan ulanmadi: {e}")

    # Shu Instagram allaqachon boshqa profilga ulangan bo'lsa — o'shani yangilaymiz, aks holda tanlangan profilni
    existing = db.account_by_ig(ig_id, include_inactive=True) or (db.get_account(info["profil"]) if info.get("profil") else None)
    fields = dict(ig_user_id=ig_id, ig_username=username, ig_token=token["access_token"], active=1)
    if existing:
        db.update_account(existing["id"], **fields)
        acc_id = existing["id"]
    else:
        acc_id = db.add_account(name=username or "Yangi profil", categories="*", business_text="",
                                settings_yaml=default_settings_yaml(), **fields)
    db.kv_set(f"token_refreshed:{acc_id}", iso())
    agent.reload()
    profile = agent.profiles.get(acc_id)
    note = ""
    if profile:
        try:
            await profile.ig.subscribe_webhooks()
        except Exception as e:  # noqa: BLE001
            note = f" Webhook obunasi xato: {e}"
        await agent.refresh_posts(profile)
    db.log("tizim", f"Instagram ulandi: @{username}", acc_id)
    return back(f"/profil/{acc_id}", ok=f"@{username} ulandi.{note} Endi mahsulotlari va biznes matnini tekshiring.")


SIMPLE_SETTINGS = [
    # (yo'l, turi, nomi, guruh)
    ("agent.ism", "text", "Agent o'zini qanday tanishtiradi", "Agent"),
    ("agent.uslub", "area", "Yozish uslubi", "Agent"),
    ("direct.yoqilgan", "bool", "Direct xabarlarga javob beradi", "Direct va sotuv"),
    ("sotuv.narx_aytish", "bool", "Narxni aytadi", "Direct va sotuv"),
    ("sotuv.operatorga_uzatish", "bool", "Murakkab savolda operatorni chaqiradi", "Direct va sotuv"),
    ("agent.max_javoblar", "int", "Bitta dialogda ko'pi bilan nechta javob", "Direct va sotuv"),
    ("sotuv.lid_savollari", "lines", "Raqamdan keyin so'raladigan savollar (har qatorda bittadan)", "Direct va sotuv"),
    ("sotuv.raqam_tasdiq_matni", "area", "Raqam olinganda yuboriladigan matn", "Direct va sotuv"),
    ("komment.yoqilgan", "bool", "Kommentlarga javob beradi", "Kommentlar"),
    ("komment.directga_yozish", "bool", "Savol yozganga Direct'da yozadi", "Kommentlar"),
    ("komment.neytral_kommentga_javob", "bool", "«Mashallah», emojiga rahmat yozadi", "Kommentlar"),
    ("moderatsiya.yoqilgan", "bool", "Haqorat va spamni tozalaydi", "Kommentlar"),
    ("komment.cta_matni", "text", "Komment ostidagi yozuv", "Kommentlar"),
    ("eslatma.yoqilgan", "bool", "Jim qolgan mijozga eslatma yuboradi", "Eslatma va xotira"),
    ("eslatma.kechikish_daqiqa", "int", "Eslatma necha daqiqadan keyin", "Eslatma va xotira"),
    ("xotira.mijozga_darhol_yuborish", "bool", "Telegram'dagi javobingizni mijozga darhol yetkazadi", "Eslatma va xotira"),
    ("operator_yozsa_ai_toxtash_soat", "int", "Siz qo'lda yozsangiz AI necha soat jim turadi", "Eslatma va xotira"),
    ("test_rejimi.yoqilgan", "bool", "Test rejimi — faqat test akkauntlarga javob beradi", "Test rejimi"),
    ("test_rejimi.usernamelar", "lines", "Test akkauntlar (har qatorda bitta username)", "Test rejimi"),
]


def _set_path(data: dict, path: str, value) -> None:
    node = data
    parts = path.split(".")
    for part in parts[:-1]:
        if not isinstance(node.get(part), dict):
            node[part] = {}
        node = node[part]
    node[parts[-1]] = value


@app.post("/profil/{acc_id}/sozlamalar")
async def profile_settings_save(acc_id: int, request: Request, _: str = Depends(admin)):
    acc = db.get_account(acc_id)
    if not acc:
        raise HTTPException(404)
    form = await request.form()
    data = validate_yaml_dict(acc.get("settings_yaml") or default_settings_yaml())
    for path, kind, _label, _group in SIMPLE_SETTINGS:
        raw = form.get(path)
        if kind == "bool":
            value = raw == "1"
        elif kind == "int":
            try:
                value = int(str(raw).strip())
            except ValueError:
                continue  # bo'sh yoki noto'g'ri — eski qiymat qoladi (0 bo'lsa AI umuman javob bermay qo'yardi)
        elif kind == "lines":
            value = [x.strip().lstrip("@") if "username" in path else x.strip()
                     for x in str(raw or "").splitlines() if x.strip()]
        else:
            value = str(raw or "").replace("\r\n", "\n").strip()
        _set_path(data, path, value)
    db.update_account(acc_id, settings_yaml=yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=1000))
    agent.reload()
    return back(f"/profil/{acc_id}#sozlamalar", ok="Sozlamalar saqlandi")


@app.post("/profil/{acc_id}/ai")
async def profile_ai(acc_id: int, holat: str = Form(...), qaytish: str = Form("/"), _: str = Depends(admin)):
    """AI javob berishini shu profil uchun yoqadi yoki o'chiradi. Yoqilganda test rejimi ham o'chadi: aks holda AI jim qolaveradi."""
    acc = db.get_account(acc_id)
    if not acc:
        raise HTTPException(404)
    on, fields = holat == "yoq", {}
    if on:
        data = validate_yaml_dict(acc.get("settings_yaml") or default_settings_yaml())
        if (data.get("test_rejimi") or {}).get("yoqilgan"):
            _set_path(data, "test_rejimi.yoqilgan", False)
            fields["settings_yaml"] = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=1000)
    db.update_account(acc_id, ai_on=int(on), **fields)
    agent.reload()
    db.log("tizim", f"AI javob berishi {'yoqildi' if on else 'o‘chirildi'} (panel)", acc_id)
    text = (f"{acc['name']}: AI yoqildi. Endi yozgan mijozlarga o'zi javob beradi." if on else
            f"{acc['name']}: AI jim turadi. Xabarlar yozilib boradi, raqam qoldirganlar Telegram'ga lid bo'lib keladi.")
    return back(_inner_path(qaytish), ok=text)


@app.post("/profil/{acc_id}/tarix")
async def profile_history(acc_id: int, _: str = Depends(admin)):
    prof = agent.profiles.get(acc_id)
    if not prof or not (prof.account.get("ig_token") and prof.ig_id):
        return back(f"/profil/{acc_id}", xato="Avval Instagram'ni ulang — tarix Instagram'dan o'qiladi.")
    db.kv_set(f"tarix:{acc_id}", json.dumps({"holat": "ishlayapti", "vaqt": iso()}))

    async def run():
        try:
            await agent.import_history(prof)
        except Exception as e:  # noqa: BLE001
            db.kv_set(f"tarix:{acc_id}", json.dumps({"holat": "xato", "xato": str(e)[:300], "vaqt": iso()}, ensure_ascii=False))
    agent.spawn(run())
    msg = "Eski yozishmalar o'qilmoqda… Bir-ikki daqiqadan keyin sahifani yangilang."
    if agent.ai is None:
        msg += " (Claude kaliti yo'q — yozishmalar faqat saqlanadi, tahlil qilinmaydi.)"
    return back(f"/profil/{acc_id}#tarix", ok=msg)


@app.post("/profil/{acc_id}/tekshirish")
async def profile_check(acc_id: int, _: str = Depends(admin)):
    acc = db.get_account(acc_id)
    if not acc or not acc.get("ig_token"):
        return back(f"/profil/{acc_id}", xato="Avval Instagram tokenni kiriting")
    ig = make_ig({**acc, "ig_user_id": "me"})
    try:
        me = await ig.me()
        ig_id = str(me.get("user_id") or me.get("id"))
        db.update_account(acc_id, ig_user_id=ig_id, ig_username=me.get("username") or acc.get("ig_username"))
        await make_ig({**acc, "ig_user_id": ig_id}).subscribe_webhooks()
    except Exception as e:  # noqa: BLE001
        return back(f"/profil/{acc_id}", xato=f"Instagram javobi: {e}")
    agent.reload()
    await agent.refresh_posts(agent.profiles.get(acc_id))
    return back(f"/profil/{acc_id}", ok=f"Ulandi: @{me.get('username')} (ID {ig_id}), webhook obunasi yoqildi")


# --- Mahsulotlar ---
@app.get("/mahsulotlar")
async def products(request: Request, _: str = Depends(admin), kategoriya: str = "", q: str = "", xato: str = "", ok: str = ""):
    from collections import Counter
    everything = db.list_products()
    items = [p_ for p_ in everything if not kategoriya or p_["category"] == kategoriya]
    if q.strip():
        needle = q.strip().lower()
        items = [p_ for p_ in items if needle in (p_["name"] or "").lower() or needle in (p_.get("keywords") or "").lower()]
    cat_counts = sorted(Counter(p_["category"] for p_ in everything).items(), key=lambda x: -x[1])
    return render(request, "products.html", products=items, total=len(everything), categories=db.product_categories(),
                  cat_counts=cat_counts, kategoriya=kategoriya, q=q,
                  catalog_url=db.kv_get("catalog_url", env.catalog_csv_url), xato=xato, ok=ok, sites=_sites(), cpa_sites=PICKED,
                  import_status=json.loads(db.kv_get("import_status", "{}") or "{}"), site_sync_hours=env.site_sync_hours)


@app.get("/mahsulot/{pid}")
async def product_page(pid: int, request: Request, _: str = Depends(admin), xato: str = ""):
    product = db.get_product(pid) if pid else {"id": 0, "post_ids": [], "in_stock": 1}
    if product is None:
        raise HTTPException(404)
    posts = [p for prof in agent.profiles.values() for p in prof.posts]
    return render(request, "product.html", xato=xato, p=product, categories=db.product_categories(), posts=posts,
                  memory=[m for m in db.list_memory() if m["product_id"] == pid] if pid else [])


@app.post("/mahsulot/{pid}")
async def product_save(pid: int, name: str = Form(...), category: str = Form(...), price: str = Form(""),
                       price_note: str = Form(""), description: str = Form(""), variants: str = Form(""),
                       in_stock: str = Form(""), keywords: str = Form(""), template: str = Form(""),
                       post_ids: str = Form(""), old_price: str = Form(""), amal: str = Form("saqlash"), _: str = Depends(admin)):
    if amal == "ochirish" and pid:
        db.delete_product(pid)
        return back("/mahsulotlar", ok="Mahsulot o'chirildi")
    fields = dict(name=name.strip(), category=category.strip() or "Umumiy", price=catalog.parse_price(price),
                  price_note=price_note.strip(), description=description.strip(), variants=variants.strip(),
                  in_stock=1 if in_stock else 0, keywords=keywords.strip(), template=template.strip(),
                  post_ids=[x.strip() for x in post_ids.replace(",", " ").split() if x.strip()],
                  old_price=catalog.parse_price(old_price))
    if pid:
        try:
            db.update_product(pid, **fields)
        except sqlite3.IntegrityError:
            return back(f"/mahsulot/{pid}", xato=f"«{fields['category']}» kategoriyasida «{fields['name']}» nomli mahsulot allaqachon bor.")
    else:
        pid = db.upsert_product(**fields, source="qolda")
    return back("/mahsulotlar", ok=f"«{fields['name']}» saqlandi")


@app.post("/mahsulotlar/import")
async def products_import(fayl: UploadFile = File(...), _: str = Depends(admin)):
    raw = await fayl.read()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp1251", errors="replace")
    count, errors = catalog.import_csv(db, text)
    return back("/mahsulotlar", xato="; ".join(errors[:5]) if errors else None, ok=f"{count} ta mahsulot yuklandi")


@app.post("/mahsulotlar/sheets")
async def products_sheets(url: str = Form(""), _: str = Depends(admin)):
    db.kv_set("catalog_url", url.strip())
    if not url.strip():
        return back("/mahsulotlar", ok="Google Sheets ulanishi o'chirildi")
    try:
        count, errors = await catalog.sync_from_url(db, url.strip())
    except Exception as e:  # noqa: BLE001
        return back("/mahsulotlar", xato=f"Jadvalni o'qib bo'lmadi: {e}. Jadval «Havolaga ega hamma ko'ra oladi» bo'lishi kerak.")
    return back("/mahsulotlar", ok=f"Google Sheets ulandi: {count} ta mahsulot. Har {env.catalog_sync_minutes} daqiqada yangilanadi.")


# --- CPA oqimlari: qaysi mahsulot qaysi oqimga ketadi ---
@app.get("/oqimlar")
async def streams_page(request: Request, _: str = Depends(admin), xato: str = "", ok: str = ""):
    own = {a["name"]: db.account_products(a["id"]) for a in db.list_accounts()}
    rows = [{**p, "offer": offer_id(p), "site": site_of(p) or SITES["shox"], "problem": problem(p), "own": [name for name, mine in own.items() if mine.get(p["id"], {}).get("stream")]}
            for p in db.list_products()]
    rows.sort(key=lambda p: (p["offer"] is None, p["category"] or "", p["name"] or ""))
    return render(request, "streams.html", rows=rows, ready=sum(p["problem"] is None for p in rows), cpa_sites=SITES.values(), xato=xato, ok=ok)


@app.post("/oqimlar")
async def streams_save(request: Request, _: str = Depends(admin)):
    form, changed, errors = await request.form(), 0, []
    for p in db.list_products():
        if f"oqim_{p['id']}" not in form:
            continue
        p = db.get_product(p["id"])
        if p is None:
            continue  # shu saqlashda boshqa mahsulotga qo'shib yuborilgan nusxa
        stream, number = str(form[f"oqim_{p['id']}"]).strip(), str(form.get(f"raqam_{p['id']}", "")).strip()
        site = SITES.get(str(form.get(f"sayt_{p['id']}")), site_of(p) or SITES["shox"])
        if link := parse_link(number):  # raqam o'rniga havola qo'yilgan
            site, number = link
        if number and not (number.isascii() and number.isdigit() and len(number) < 9):
            errors.append(f"«{p['name']}»: raqam faqat sondan iborat bo'lishi yoki mahsulot havolasi bo'lishi kerak")
            continue
        touched = False
        if stream != (p.get("stream") or ""):
            db.update_product(p["id"], stream=stream)
            touched = True
        if (number or offer_id(p)) and (number, site) != (offer_id(p), site_of(p)):
            try:
                db.set_offer(p["id"], number, site.host)
                touched = True
            except ValueError as e:
                errors.append(f"«{p['name']}»: {e}")
        changed += touched
    return back("/oqimlar", xato="; ".join(errors[:3]) or None, ok=f"Saqlandi: {changed} ta mahsulot o'zgardi")


# --- Saytdan import (shoxmarket.uz va boshqalar) ---
def _sites() -> list[dict]:
    try:
        return json.loads(db.kv_get("sites", "[]"))
    except json.JSONDecodeError:
        return []


def _save_site(entry: dict) -> None:
    sites = [s for s in _sites() if s["url"] != entry["url"]] + [entry]
    db.kv_set("sites", json.dumps(sites, ensure_ascii=False))


async def _run_site_import(url: str, category: str, max_products: int, mapping: str = "") -> None:
    db.kv_set("import_status", json.dumps({"url": url, "holat": "ishlayapti", "boshlandi": iso()}, ensure_ascii=False))
    report = await scraper.import_site(db, url, ai=agent.ai, category=category, max_products=max_products,
                                       category_map=scraper.parse_category_map(mapping))
    _save_site({"url": url, "category": category, "max": max_products, "mapping": mapping, "oxirgi": iso(),
                "natija": report.summary()})
    db.kv_set("import_status", json.dumps({"url": url, "holat": "tugadi", "natija": report.summary(),
                                           "xatolar": report.errors[:5], "tugadi": iso()}, ensure_ascii=False))


@app.post("/mahsulotlar/sayt")
async def products_site(url: str = Form(...), kategoriya: str = Form(""), soni: str = Form("300"), moslash: str = Form(""),
                        _: str = Depends(admin)):
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    picked = next((s for s in PICKED if urlparse(url).netloc.lower().removeprefix("www.") == s.host and not parse_link(url)), None)
    if picked:  # yuzlab begona mahsulot birdan sotuvga chiqib ketmasin
        return back(f"/mahsulotlar/cpa/{picked.key}", ok=f"{picked.name} mahsulotlarini shu yerdan tanlab qo'shing.")
    status = json.loads(db.kv_get("import_status", "{}") or "{}")
    if status.get("holat") == "ishlayapti":
        return back("/mahsulotlar", xato="Boshqa import hali tugamadi — biroz kuting.")
    max_products = max(1, min(int(soni) if soni.strip().isdigit() else 300, 1000))
    if not moslash.strip():
        moslash = next((s.get("mapping", "") for s in _sites() if s["url"] == url), "")
    agent.spawn(_run_site_import(url, kategoriya.strip(), max_products, moslash.replace("\r\n", "\n").strip()))
    return back("/mahsulotlar", ok=f"{urlparse(url).netloc} dan import boshlandi. Bir-ikki daqiqadan keyin sahifani yangilang.")


def _picked_site(key: str):
    if site := next((s for s in PICKED if s.key == key), None):
        return site
    raise HTTPException(404)


@app.get("/mahsulotlar/cpa/{key}")
async def cpa_offers(key: str, request: Request, _: str = Depends(admin)):
    """CPA saytdagi mahsulotlar: sotiladiganlari tanlab katalogga qo'shiladi."""
    site, offers, down = _picked_site(key), [], ""
    try:
        offers = await market.offers(site)
    except SiteDown as e:
        down = str(e)
    have = {offer_id(p): p["id"] for p in db.list_products() if site_of(p) is site}
    return render(request, "cpa.html", site=site, offers=[{**o, "mine": have.get(str(o["id"]))} for o in offers], down=down,
                  categories=db.product_categories())


@app.post("/mahsulotlar/cpa/{key}")
async def cpa_add(key: str, request: Request, _: str = Depends(admin)):
    site, form = _picked_site(key), await request.form(max_fields=20_000)
    page, category = f"/mahsulotlar/cpa/{key}", str(form.get("kategoriya") or "").strip()
    numbers = {int(v) for v in form.getlist("tanlandi") if str(v).isdigit()}
    if not numbers:
        return back(page, xato="Avval mahsulotlarni belgilang.")
    if not category:
        return back(page, xato="Kategoriya yozilmagan: agent mahsulotni qaysi profil sotishini shundan biladi.")
    try:
        added = await market.add(site, numbers, category)
    except SiteDown as e:
        return back(page, xato=f"{e}. Birozdan keyin qayta urinib ko'ring.")
    agent.reload()
    return back(page, ok=f"{len(added)} ta mahsulot «{category}» kategoriyasiga qo'shildi. Endi Oqimlar sahifasida oqim kalitini yozing.")


@app.post("/mahsulotlar/sayt/ochirish")
async def products_site_remove(url: str = Form(...), _: str = Depends(admin)):
    db.kv_set("sites", json.dumps([s for s in _sites() if s["url"] != url], ensure_ascii=False))
    return back("/mahsulotlar", ok="Sayt avtomatik yangilanishdan olib tashlandi (mahsulotlar katalogda qoladi).")


@app.get("/mahsulotlar/namuna.csv")
async def products_template(_: str = Depends(admin)):
    return Response(catalog.CSV_TEMPLATE, media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=katalog_namuna.csv"})


# --- Xotira ---
@app.get("/xotira")
async def memory_page(request: Request, _: str = Depends(admin), profil: int = 0, ok: str = ""):
    cur = current_profile(request, profil)
    return render(request, "memory.html", cur=cur, memory=db.list_memory(cur and cur["id"]), products=db.list_products(), ok=ok)


@app.post("/xotira/{mid}")
async def memory_save(mid: int, question: str = Form(""), answer: str = Form(""), account_id: str = Form(""),
                      product_id: str = Form(""), amal: str = Form("saqlash"), _: str = Depends(admin)):
    if amal == "ochirish":
        db.delete_memory(mid)
        return back("/xotira", ok="O'chirildi")
    if not question.strip() or not answer.strip():
        return back("/xotira")
    if mid:
        db.update_memory(mid, question, answer, _opt_int(account_id), _opt_int(product_id))
    else:
        db.add_memory(question, answer, _opt_int(account_id), _opt_int(product_id), "panel")
    return back("/xotira", ok="Saqlandi")


# --- Javobsiz savollar ---
@app.get("/savollar")
async def gaps(request: Request, _: str = Depends(admin), profil: int = 0, ok: str = "", xato: str = ""):
    cur = current_profile(request, profil)
    return render(request, "gaps.html", cur=cur, gaps=db.list_gaps(cur["id"]) if cur else [], ok=ok, xato=xato)


@app.post("/savollar/guruhga")
async def gaps_to_telegram(request: Request, _: str = Depends(admin)):
    """Tanlangan profilning javob kutayotgan savollarini Telegram guruhga yuborish — Reply qilib javob berish uchun."""
    cur = current_profile(request)
    if not (env.telegram_bot_token and env.telegram_chat_id):
        return back("/savollar", xato="Avval Telegram bot va guruhni ulang (Ulanishlar).")
    sent = 0
    for gap in db.list_gaps(cur and cur["id"], status="kutilmoqda")[:15]:
        prof = agent.profiles.get(gap["account_id"])
        if prof:
            await agent._send_gap(prof, gap, None, db.get_product(gap.get("product_id")))
            sent += 1
    return back("/savollar", ok=f"{sent} ta savol guruhga yuborildi — Telegram'da Reply qilib javob yozing.")


@app.post("/savollar/{gap_id}")
async def gap_answer(gap_id: int, javob: str = Form(""), qamrov: str = Form("profil"), amal: str = Form("saqlash"),
                     _: str = Depends(admin)):
    if not db.get_gap(gap_id):
        raise HTTPException(404)
    if amal == "etiborsiz":
        db.set_gap(gap_id, None, "e'tiborsiz")
        return back("/savollar")
    sent = await agent.answer_gap(gap_id, javob, source="panel", scope=qamrov)
    return back("/savollar", ok=f"Xotiraga saqlandi{f', {sent} ta mijozga yuborildi' if sent else ''}")


# --- Dialoglar va kommentlar ---
@app.get("/dialoglar")
async def dialogs(request: Request, _: str = Depends(admin), profil: int = 0, q: str = "", filtr: str = ""):
    cur = current_profile(request, profil)
    return render(request, "inbox.html", cur=cur, conv=None, q=q, filtr=filtr,
                  convs=db.list_convs(cur["id"], q=q, filtr=filtr) if cur else [])


@app.get("/dialog/{conv_id}")
async def dialog(conv_id: str, request: Request, _: str = Depends(admin), q: str = "", filtr: str = "", xato: str = ""):
    conv = db.get_conv(conv_id)
    if not conv:
        raise HTTPException(404)
    db.mark_seen(conv_id)
    account = db.get_account(conv["account_id"])
    return render(request, "inbox.html", cur=account, conv=conv, q=q, filtr=filtr, xato=xato,
                  convs=db.list_convs(conv["account_id"], q=q, filtr=filtr), items=view.thread(db.history(conv_id, 200), db.media_by_message(conv_id)),
                  active=agent.ai_active(conv), can_write=agent.dm_window_open(conv_id), **_cpa_panel(account, conv))


def _cpa_panel(account: dict, conv: dict) -> dict:
    """Suhbatdagi «CPA saytga yuborish» qatori va oynasi. Lid (telefon) bo'lmasa — bo'sh."""
    lead = db.last_lead(conv["id"])
    if not lead or not lead["phone"]:
        return {"lead": None}
    note, unsure = agent.cpa_note(lead)
    choices = [{**p, "ready": bool(market.api_key(p["site"].key))} for p in agent.cpa_choices(account, lead)]
    return {"lead": lead, "cpa_note": note, "cpa_unsure": unsure, "cpa_choices": choices, "lead_name": agent.lead_name(lead, conv) or "",
            "cpa_product": next((p for p in choices if p["id"] == lead["data"].get("product_id")), None)}


@app.post("/dialog/{conv_id}/cpa")
async def dialog_cpa(conv_id: str, _: str = Depends(admin), lid: int = Form(...), mahsulot: str = Form(""), ism: str = Form(""),
                     telefon: str = Form(""), qayta: str = Form("")):
    lead, url = db.get_lead(lid), f"/dialog/{quote(conv_id)}"
    if not lead or lead["conv_id"] != conv_id:
        raise HTTPException(404)
    phone, product_id = extract_phone(telefon), _opt_int(mahsulot)
    if not phone or not product_id or not ism.strip():
        return back(url, xato="Telefon raqami noto'g'ri. Masalan: +998 90 123 45 67" if not phone else "Mahsulot va ismni kiriting")
    r = await agent.send_to_cpa(lid, "Panel", product_id, " ".join(ism.split())[:100], phone, force=bool(qayta))
    if r.status != "yuborildi":
        return back(url, xato=f"Yuborilmadi: {r.message}")
    return back(url, ok="CPA saytga yuborildi" + (f". Buyurtma raqami: {r.market_id}" if r.market_id else ""))


@app.get("/media/{media_id}")
async def media_file(media_id: int, _: str = Depends(admin)):
    """Suhbatdagi rasm: faqat panelga kirgan odamga."""
    row = db.get_media(media_id)
    path = agent.media_dir / row["file"] if row and row["file"] else None
    if not path or not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, media_type=media.TYPES[path.suffix[1:]], headers={
        "Cache-Control": "private, max-age=604800", "X-Content-Type-Options": "nosniff"})


@app.post("/dialog/{conv_id}/ai")
async def dialog_toggle(conv_id: str, holat: str = Form(...), _: str = Depends(admin)):
    if holat == "yoq":
        db.update_conv(conv_id, ai_enabled=1, paused_until=None, handoff_sent=0, ai_replies=0)
    else:
        db.update_conv(conv_id, ai_enabled=0)
    return RedirectResponse(f"/dialog/{quote(conv_id)}", 303)


@app.post("/dialog/{conv_id}/yuborish")
async def dialog_send(conv_id: str, matn: str = Form(...), _: str = Depends(admin)):
    sent = await agent.send_operator_message(conv_id, matn)
    return back(f"/dialog/{quote(conv_id)}", xato=None if sent else "Xabar yuborilmadi. Instagram ruxsat bermadi yoki aloqa uzildi.")


# --- Boshqaruv agenti (egasi bilan suhbat: hisobot, buyruqlar, tasdiq kartalari) ---
def _control_json(rows: list[dict]) -> list[dict]:
    return [{"id": m["id"], "role": m["role"], "text": m["text"], "vaqt": view.local_time(m.get("created_at"), "%H:%M"),
             "action_id": m.get("action_id"), "title": m.get("title"), "details": m.get("details"),
             "status": m.get("action_status"), "result": m.get("action_result")} for m in rows]


@app.get("/boshqaruv")
async def control_page(request: Request, _: str = Depends(admin)):
    msgs = _control_json(db.control_messages(200))
    pending = sum(1 for m in msgs if m["role"] == "action" and m["status"] == "kutilmoqda")
    today = db.period_report(1)
    stats = {k: sum(r[k] for r in today) for k in ("yozgan_mijozlar", "lidlar", "javobsiz_savollar", "operator_kerak_dialoglar")}
    return render(request, "control.html", messages=msgs, pending=pending, stats=stats)


@app.post("/boshqaruv/xabar")
async def control_message(request: Request, _: str = Depends(admin)):
    body = await request.json()
    rows = await control.chat(str(body.get("matn") or ""))
    return {"messages": _control_json(rows)}


@app.post("/boshqaruv/amal/{action_id}")
async def control_decide(action_id: int, request: Request, _: str = Depends(admin)):
    body = await request.json()
    last = (db.control_messages(1) or [{"id": 0}])[-1]["id"]
    try:
        action = await control.decide(action_id, bool(body.get("tasdiq")))
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"status": action["status"], "result": action.get("result"),
            "messages": _control_json(db.control_messages(after_id=last))}


@app.post("/boshqaruv/tozalash")
async def control_clear(_: str = Depends(admin)):
    db.clear_control_messages()
    return RedirectResponse("/boshqaruv", 303)


@app.get("/kommentlar")
async def comments(request: Request, _: str = Depends(admin), profil: int = 0, filtr: str = ""):
    cur = current_profile(request, profil)
    groups = {"savol": ("SAVOL", "XARID"), "salbiy": ("SHIKOYAT", "SALBIY", "HAQORAT", "SPAM"), "kutmoqda": ("?",)}
    rows = db.list_comments(cur["id"]) if cur else []
    counts = {k: sum(r["category"] in cats for r in rows) for k, cats in groups.items()}
    prof = agent.profiles.get(cur["id"]) if cur else None
    for r in rows:
        key = conv_key(r["account_id"], r["user_id"]) if r["user_id"] else ""
        r["dialog"] = key if key and db.get_conv(key) else None
    return render(request, "comments.html", cur=cur, filtr=filtr, counts=counts, total=len(rows),
                  comments=[r for r in rows if filtr not in groups or r["category"] in groups[filtr]],
                  posts={str(p.get("id")): p for p in (prof.posts if prof else [])})


@app.post("/telegram/test")
async def telegram_test(_: str = Depends(admin)):
    chats = {env.telegram_chat_id} | {a["tg_chat_id"] for a in db.list_accounts() if a.get("tg_chat_id")}
    results = []
    for chat in filter(None, chats):
        results.append(bool(await tg.send("✅ Sotuv agenti: Telegram ulangan, lidlar va savollar shu yerga keladi.", chat)))
    if env.public_url and env.telegram_webhook_secret:
        await tg.set_webhook(f"{env.public_url}/telegram/webhook", env.telegram_webhook_secret)
    db.log("telegram", f"test xabar: {sum(results)}/{len(results)} guruhga yuborildi")
    return RedirectResponse("/", 303)
