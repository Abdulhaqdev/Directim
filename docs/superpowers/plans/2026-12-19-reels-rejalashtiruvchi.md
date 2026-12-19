# Reels rejalashtiruvchi — ishga tushirish rejasi

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Panelga yuklangan reellarni belgilangan vaqtda main yoki trial sifatida avtomatik joylash va profil chegarasidan oshgan trial reellar haqida Telegram va panelda eslatish.

**Architecture:** Yangi `app/reels.py` modulida `ReelScheduler` joylash, kuzatish va tozalashni bajaradi. Ma'lumotlar SQLite'dagi yangi `reels` jadvalida turadi. Instagram chaqiruvlari mavjud `Instagram` klientiga, Telegram matnlari `app/telegram.py` ga, tugmalar `Agent.handle_callback` ga qo'shiladi. Mavjud fon jarayoni har daqiqada scheduler'ni chaqiradi. Joylash `agent.spawn` orqali alohida vazifada yuradi, shuning uchun Direct javoblarini to'xtatmaydi.

**Tech Stack:** Python 3, FastAPI, SQLite (`app/db.py` uslubida), httpx, Jinja2, pytest, `ffprobe` (ffmpeg).

**Spec:** `docs/superpowers/specs/2026-12-18-reels-rejalashtiruvchi-design.md`

## Global Constraints

- Vaqt kiritish Toshkent vaqtida (UTC+5), bazada UTC ISO (`db.iso()`).
- Trial: `trial_params={"graduation_strategy":"MANUAL"}`. Main: `share_to_feed=true`.
- `status` qiymatlari: `rejada`, `joylanmoqda`, `joylandi`, `xato`, `bekor`. `decision`: `chiqarildi`, `kerak_emas`, NULL. `kind`: `main`, `trial`.
- Profil sozlamasi: `reels.trial_chegarasi` (standart 2000), `reels.kuzatish_kunlari` (standart 7).
- Video: mp4/mov, ≤ 95 MB, 3–900 soniya, kodek h264 yoki hevc. 9:16 bo'lmasa ogohlantirish beriladi, rad etilmaydi.
- Kechikish chegarasi 2 soat. Qayta urinish 1 marta, 15 daqiqadan keyin. Konteyner holati har 15 soniyada, ko'pi bilan 15 daqiqa so'raladi. Limit to'lsa 30 daqiqaga suriladi.
- Kuzatuv har 60 daqiqada. Eslatma har reelga bitta. Joylangandan 3 kun keyin fayl diskdan o'chiriladi.
- Ochiq video havolasi: `{PUBLIC_URL}/reels-media/{media_token}.{ext}`. Faqat `rejada` yoki `joylanmoqda` holatida beriladi, aks holda 404.
- UI matnlari o'zbek (lotin) tilida, mavjud panel uslubida.
- Testlar Instagram'ga ham, Telegram'ga ham haqiqiy so'rov yubormaydi (soxta klientlar bilan).

## Review Focus

1. **Instagram videoni yuklab ololmaydi** (Cloudflare to'sadi, havola 404). Konteyner `ERROR` qaytaradi. Kutiladigan natija: reel `xato` holatiga o'tadi, Instagram'ning xato matni saqlanadi va Telegram'ga yuboriladi. Test 4-vazifada: `test_container_error_marks_failed_after_retry`.
2. **Bir reel ikki marta joylanishi.** Fon jarayonining ikki aylanishi bir vaqtga to'g'ri kelishi mumkin. Kutiladigan natija: bitta joylash. Test 4-vazifada: `test_run_due_twice_publishes_once`.
3. **Server joylash o'rtasida qayta ishga tushadi.** Kutiladigan natija: takror joylanmaydi, chala qolgan konteyner davom ettiriladi. Test 4-vazifada: `test_recover_stuck_resumes_container` va `test_recover_stuck_with_media_id_marks_done`.
4. **Profil o'chirilgan yoki tokeni yo'q.** Kutiladigan natija: `xato` holati, aniq sabab yoziladi, fon jarayoni yiqilmaydi. Test 4-vazifada: `test_profile_without_token_fails_cleanly`.
5. **Vaqt mintaqasi xatosi.** Panelda 09:00 kiritilsa, reel 04:00 UTC da chiqishi kerak. Test 1-vazifada: `test_parse_local_time_tashkent`.

---

### Task 1: Baza jadvali va video tekshiruvi

**Files:**
- Modify: `app/db.py` (SCHEMA ga `reels` jadvali, `DB` ga metodlar)
- Create: `app/reels.py` (konstantalar, `parse_local_time`, `probe_video`, `VideoError`)
- Modify: `config/sozlamalar.yaml` (yangi `reels:` bo'limi)
- Test: `tests/test_reels.py`

**Interfaces:**
- Produces (db.py):
  - `add_reel(account_id: int, video_path: str, media_token: str, caption: str, kind: str, publish_at: str) -> int`
  - `get_reel(reel_id: int) -> dict | None`, `get_reel_by_token(token: str) -> dict | None`
  - `update_reel(reel_id: int, **fields) -> None`
  - `list_reels(statuses: tuple[str, ...] | None = None, limit: int = 200) -> list[dict]`, saralanishi `publish_at`
  - `claim_due_reels(now_iso: str) -> list[dict]`: `status='rejada' AND publish_at <= now_iso` qatorlarini bitta lock ostida `joylanmoqda` ga o'tkazadi va qaytaradi
  - `reels_to_watch(since_iso: str) -> list[dict]`: `kind='trial' AND status='joylandi' AND decision IS NULL AND alert_sent_at IS NULL AND published_at >= since_iso`
  - `reels_needing_decision() -> list[dict]`: `alert_sent_at IS NOT NULL AND decision IS NULL`
  - `reels_for_cleanup(before_iso: str) -> list[dict]`: `status IN ('joylandi','xato','bekor') AND video_path != '' AND COALESCE(published_at, created_at) < before_iso`
- Jadval ustunlari: `id, account_id, video_path, media_token UNIQUE, caption, kind, publish_at, status DEFAULT 'rejada', attempts INTEGER DEFAULT 0, container_id, media_id, permalink, error, views INTEGER, views_at, alert_sent_at, decision, created_at, published_at`.
- Produces (reels.py): `MAX_UPLOAD_BYTES = 95 * 1024 * 1024`, `LATE_LIMIT = timedelta(hours=2)`, `RETRY_DELAY = timedelta(minutes=15)`, `QUOTA_DELAY = timedelta(minutes=30)`, `POLL_INTERVAL = 15`, `POLL_TIMEOUT = 900`, `CLEANUP_AFTER = timedelta(days=3)`, `TASHKENT = timezone(timedelta(hours=5))`
  - `parse_local_time(value: str) -> datetime`: `"YYYY-MM-DDTHH:MM"` (Toshkent) → UTC `datetime`. Noto'g'ri qiymatda `ValueError`.
  - `@dataclass VideoInfo(duration: float, width: int, height: int, vcodec: str)`
  - `class VideoError(Exception)`
  - `probe_video(path: str) -> tuple[VideoInfo, list[str]]`: `ffprobe -v error -print_format json -show_streams -show_format` ni ishga tushiradi. Global Constraints'dagi chegaralarga to'g'ri kelmasa `VideoError` (o'zbekcha sabab bilan), aks holda `(info, ogohlantirishlar)`. `ffprobe` topilmasa `VideoError("Serverda ffprobe o'rnatilmagan")`.

- [ ] **Step 1: Write the failing tests**

```python
def test_reel_lifecycle_in_db():
    db = DB(":memory:")
    rid = db.add_reel(1, "/tmp/a.mp4", "tok1", "matn", "trial", "2026-12-20T04:00:00+00:00")
    assert db.get_reel(rid)["status"] == "rejada"
    assert db.claim_due_reels("2026-12-20T03:59:00+00:00") == []
    claimed = db.claim_due_reels("2026-12-20T04:00:00+00:00")
    assert [r["id"] for r in claimed] == [rid] and db.get_reel(rid)["status"] == "joylanmoqda"
    assert db.claim_due_reels("2026-12-20T05:00:00+00:00") == []          # ikkinchi marta olinmaydi
    db.update_reel(rid, status="joylandi", published_at="2026-12-20T04:01:00+00:00")
    assert [r["id"] for r in db.reels_to_watch("2026-12-19T00:00:00+00:00")] == [rid]
    db.update_reel(rid, alert_sent_at="2026-12-20T06:00:00+00:00")
    assert db.reels_to_watch("2026-12-19T00:00:00+00:00") == [] and len(db.reels_needing_decision()) == 1
    assert db.get_reel_by_token("tok1")["id"] == rid

def test_parse_local_time_tashkent():
    assert parse_local_time("2026-12-20T09:00").isoformat() == "2026-12-20T04:00:00+00:00"
    with pytest.raises(ValueError):
        parse_local_time("ertaga")

def fake_ffprobe(monkeypatch, duration, w, h, codec):
    out = json.dumps({"format": {"duration": str(duration)},
                      "streams": [{"codec_type": "video", "codec_name": codec, "width": w, "height": h}]})
    monkeypatch.setattr(reels.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ""))
    monkeypatch.setattr(reels.shutil, "which", lambda name: "/usr/bin/ffprobe")

def test_probe_video_limits(monkeypatch):
    fake_ffprobe(monkeypatch, 2, 1080, 1920, "h264")
    with pytest.raises(VideoError, match="soniya"):
        probe_video("x.mp4")
    fake_ffprobe(monkeypatch, 10, 1080, 1920, "vp9")
    with pytest.raises(VideoError, match="kodek"):
        probe_video("x.mp4")
    fake_ffprobe(monkeypatch, 10, 1080, 1080, "h264")
    info, warnings = probe_video("x.mp4")
    assert info.duration == 10 and any("9:16" in w for w in warnings)
    fake_ffprobe(monkeypatch, 30, 1080, 1920, "hevc")
    assert probe_video("x.mp4")[1] == []
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m pytest tests/test_reels.py -q`
Expected: FAIL (`add_reel`, `parse_local_time` mavjud emas)

- [ ] **Step 3: Implement jadval, DB metodlari, `app/reels.py` dagi konstantalar, `parse_local_time`, `probe_video`; `sozlamalar.yaml` ga `reels: {trial_chegarasi: 2000, kuzatish_kunlari: 7}` izohlar bilan**

`CREATE TABLE IF NOT EXISTS` SCHEMA ichida (yangi jadval, ALTER kerak emas). `claim_due_reels` ning SELECT va UPDATE qismlari `self.lock` ostida bitta tranzaksiyada bajariladi.

- [ ] **Step 4: Run tests**

Run: `.venv/bin/python -m pytest -q`
Expected: hammasi PASS (eski 67 ta ham)

- [ ] **Step 5: Commit** — `git commit -m "Reels: baza jadvali va video tekshiruvi"`

---

### Task 2: Instagram joylash chaqiruvlari

**Files:**
- Modify: `app/instagram.py` (`Instagram` klassiga metodlar)
- Test: `tests/test_reels.py`

**Interfaces:**
- Produces:
  - `create_reel_container(video_url: str, caption: str, trial: bool) -> str`: `POST {user_id}/media`, params `media_type=REELS, video_url, caption`, main uchun `share_to_feed="true"`, trial uchun `trial_params=json.dumps({"graduation_strategy": "MANUAL"})`. `id` qaytaradi.
  - `container_status(container_id: str) -> tuple[str, str]`: `GET {container_id}?fields=status_code,status` → `(status_code, status)`
  - `publish_container(container_id: str) -> str`: `POST {user_id}/media_publish`, params `creation_id`. `id` (media_id) qaytaradi.
  - `media_stats(media_id: str) -> dict`: `GET {media_id}?fields=permalink,total_views_count`
  - `publishing_quota() -> tuple[int, int]`: `GET {user_id}/content_publishing_limit?fields=config,quota_usage` → `(quota_usage, config.quota_total)`

- [ ] **Step 1: Write the failing test**: `test_instagram_reel_calls_shape`. `httpx.MockTransport` bilan `Instagram.http` almashtiriladi va quyidagilar tekshiriladi:
  - trial'da so'rov parametrlarida `media_type == "REELS"` va `json.loads(trial_params) == {"graduation_strategy": "MANUAL"}` bor, `share_to_feed` yo'q;
  - main'da `share_to_feed == "true"` bor, `trial_params` yo'q;
  - `publish_container("c1")` `.../media_publish?creation_id=c1` ga boradi;
  - `publishing_quota()` `{"data":[{"quota_usage":3,"config":{"quota_total":100}}]}` dan `(3, 100)` qaytaradi.
- [ ] **Step 2: Run** `.venv/bin/python -m pytest tests/test_reels.py::test_instagram_reel_calls_shape -q`. Expected: FAIL.
- [ ] **Step 3: Implement** metodlarni mavjud `_get`/`_post` orqali (parametrlar `params=` bilan).
- [ ] **Step 4: Run** `.venv/bin/python -m pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** — `git commit -m "Instagram: reel konteyner, publish, statistika va limit chaqiruvlari"`

---

### Task 3: Telegram xabarlari va «Chiqardim» tugmalari

**Files:**
- Modify: `app/telegram.py` (xabar matnlari va tugmalar)
- Modify: `app/logic.py` (`handle_callback` ga `reel` turi)
- Test: `tests/test_reels.py`

**Interfaces:**
- Produces (telegram.py):
  - `reel_published_message(account: dict, reel: dict) -> str`: «✅ Reel joylandi (trial/main)» + matn boshi + havola
  - `reel_failed_message(account: dict, reel: dict, error: str) -> str`: «❌ Reel joylanmadi» + sabab
  - `reel_threshold_message(account: dict, reel: dict, views: int, threshold: int) -> str`: «🚀 Trial reel {views} ko'rishga yetdi (chegara {threshold}) — ilovada main'ga chiqaring» + havola. Raqamlar bo'sh joy bilan guruhlanadi (`2 140`).
  - `reel_decision_buttons(reel_id: int) -> Buttons`: `[[("✅ Chiqardim", f"reel:done:{id}"), ("❌ Kerak emas", f"reel:skip:{id}")]]`
- Produces (logic.py): callback `reel:done:<id>` → `decision="chiqarildi"`, `reel:skip:<id>` → `decision="kerak_emas"`. Xabar mavjud uslubda tahrirlanadi: «✅ Main'ga chiqarildi — {who}» yoki «❌ Kerak emas — {who}».

- [ ] **Step 1: Write the failing test**: `test_reel_callback_sets_decision`. `setup` fixture'idan (`tests/test_flow.py` dan import qilinadi) foydalaniladi: bazaga trial reel qo'shiladi, `agent.handle_telegram_update({"callback_query": {"id": "q", "data": f"reel:done:{rid}", "from": {"id": 1, "first_name": "Ali"}, "message": {"message_id": 5, "chat": {"id": -100}, "text": "x"}}}, set())` chaqiriladi. Tekshiruv: `decision == "chiqarildi"` va `"Ali"` `tg.edits[-1][2]` ichida bor. Ikkinchi test `reel:skip` → `kerak_emas`. Yana bir test: `reel_threshold_message(...)` matnida `"2 140"` va `"2 000"` bor.
- [ ] **Step 2: Run** testni. Expected: FAIL.
- [ ] **Step 3: Implement**.
- [ ] **Step 4: Run** `.venv/bin/python -m pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** — `git commit -m "Reels: Telegram xabarlari va Chiqardim/Kerak emas tugmalari"`

---

### Task 4: ReelScheduler — joylash, tiklash, kuzatish, tozalash

**Files:**
- Modify: `app/reels.py` (`ReelScheduler` klassi)
- Test: `tests/test_reels.py` (`FakeIG` ga reel metodlarini qo'shuvchi `FakeReelIG(FakeIG)`)

**Interfaces:**
- Consumes: 1-vazifadagi DB metodlari, 2-vazifadagi `Instagram` metodlari, 3-vazifadagi xabarlar, `Agent.profiles`, `Agent.spawn`, `Agent.flush`, `Profile.tg_chat`, `Profile.cfg`.
- Produces:
  - `ReelScheduler(db: DB, agent: Agent, public_url: Callable[[], str])`. `self.poll_interval = POLL_INTERVAL`, `self.poll_timeout = POLL_TIMEOUT`, testlarda 0 qilinadi.
  - `async run_due() -> int`: `claim_due_reels(iso())` natijasining har biri uchun `agent.spawn(self.publish(reel))` chaqiriladi. Olingan reellar soni qaytariladi.
  - `async publish(reel: dict) -> None`, quyidagi tartibda:
    - profil yoki token yo'q → `xato` ("Profil ulanmagan");
    - `attempts == 0` va kechikish `LATE_LIMIT` dan katta → `xato` ("Vaqti o'tdi (server o'chiq edi)") va Telegram xabari;
    - `publishing_quota` to'lgan → `rejada`, `publish_at += QUOTA_DELAY`;
    - konteyner yaratiladi va `container_id` darhol yoziladi;
    - holat so'raladi: `FINISHED` → `publish_container` → `media_stats` dan `permalink`; status `joylandi`, `published_at` yoziladi, Telegram'ga `reel_published_message` yuboriladi;
    - `ERROR`/`EXPIRED`, `IGError` yoki `poll_timeout` → `attempts += 1`. `attempts == 1` bo'lsa `rejada` va `publish_at = hozir + RETRY_DELAY`, `container_id` tozalanadi. `attempts >= 2` bo'lsa `xato`, `error` saqlanadi va `reel_failed_message` yuboriladi.
  - `async recover_stuck() -> int`: `joylanmoqda` holatidagilar: `media_id` bor → `joylandi`; `container_id` bor → `agent.spawn` orqali holat so'rash davom ettiriladi; hech biri yo'q → `rejada`.
  - `async check_trials() -> int`: `reels_to_watch(hozir − max kuzatish_kunlari)`. Har biri uchun profilning `kuzatish_kunlari` oynasi tekshiriladi, `media_stats` → `views, views_at`. `views >= trial_chegarasi` bo'lsa `reel_threshold_message` + `reel_decision_buttons`, keyin `alert_sent_at`. Yuborilgan eslatmalar soni qaytariladi. `IGError` bo'lsa o'sha reel o'tkazib yuboriladi.
  - `cleanup_files() -> int`: `reels_for_cleanup(hozir − CLEANUP_AFTER)` → fayl o'chiriladi, `video_path=''`.

- [ ] **Step 1: Write the failing tests** (har biri `run(...)`, `agent.flush()` bilan):
  - `test_due_trial_reel_published_with_trial_params`: status `joylandi`; `ig.containers[0]` da `trial=True`; `permalink` saqlangan; Telegram matnida «joylandi».
  - `test_not_due_reel_untouched`: kelajakdagi reel `rejada` holatida qoladi, `ig.containers == []`.
  - `test_run_due_twice_publishes_once`: `await asyncio.gather(s.run_due(), s.run_due())` dan keyin `len(ig.published) == 1`.
  - `test_container_error_marks_failed_after_retry`: birinchi `ERROR` → `rejada`, `attempts == 1`, `publish_at` ~15 daqiqa keyin. `publish_at` o'tgan vaqtga surilib qayta `ERROR` → `xato`, `error` ichida Instagram matni bor, Telegram'da «joylanmadi».
  - `test_late_more_than_two_hours_not_published`: `publish_at` 3 soat oldin → `xato`, «Vaqti o'tdi», `ig.containers == []`.
  - `test_quota_full_postponed`: `quota=(100, 100)` → `rejada`, `publish_at` ~30 daqiqa keyin.
  - `test_profile_without_token_fails_cleanly`: `ig_token=""` profil → `xato`, istisno chiqmaydi.
  - `test_recover_stuck_with_media_id_marks_done` va `test_recover_stuck_resumes_container`.
  - `test_trial_threshold_alert_once`: `views=1500` → eslatma yo'q. `views=2140` → bitta eslatma, tugmalar `reel:done:`. Qayta `check_trials` → yangi eslatma yo'q.
  - `test_trial_outside_window_not_checked`: `published_at` 8 kun oldin → `media_stats` chaqirilmaydi.
  - `test_cleanup_removes_old_files`: `tmp_path` faylli `joylandi` reel, `published_at` 4 kun oldin → fayl yo'q, `video_path == ""`.
- [ ] **Step 2: Run** `.venv/bin/python -m pytest tests/test_reels.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement `ReelScheduler`**. `video_url = f"{public_url()}/reels-media/{media_token}{Path(video_path).suffix}"`. Holatlarni yangilashda faqat `db.update_reel` ishlatiladi. Har joylash natijasi (joylandi, xato, surildi) panel jurnaliga `db.log("reels", matn, account_id)` bilan ham yoziladi.
- [ ] **Step 4: Run** `.venv/bin/python -m pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** — `git commit -m "Reels: rejalashtiruvchi (joylash, tiklash, trial kuzatuvi, tozalash)"`

---

### Task 5: Panel sahifasi, ochiq video havolasi va fon jarayoni

**Files:**
- Modify: `app/main.py` (marshrutlar, `reel_scheduler` obyekti, `_background_loop`, `lifespan`)
- Create: `app/templates/reels.html`
- Modify: `app/templates/base.html` (menyuda «Do'kon» guruhiga `nav_item('reels', '/reels', 'upload', 'Reels')`, chegaradan o'tganlar soni `count` bilan)
- Test: `tests/test_reels.py` (FastAPI `TestClient`, mavjud testlardagi `main` import uslubida)

**Interfaces:**
- Consumes: 1–4-vazifalar.
- Produces (marshrutlar, hammasi `Depends(admin)`, faqat media havolasidan tashqari):
  - `GET /reels`: `reels.html` ga uch ro'yxat beriladi: `kerak` (`reels_needing_decision`), `rejada` (`rejada`, `joylanmoqda`), `joylangan` (`joylandi`, `xato`, `bekor`, oxirgi 50 ta), shuningdek profillar va har profilning chegarasi.
  - `POST /reels`: forma `profil: int, video: UploadFile, matn: str, vaqt: str, turi: str`. `PUBLIC_URL` bo'sh bo'lsa xato chiqadi. Fayl `data/reels/{token}{ext}` ga bo'laklab yoziladi, `MAX_UPLOAD_BYTES` dan oshsa to'xtatiladi va o'chiriladi. Keyin `probe_video` chaqiriladi. Xato bo'lsa fayl o'chiriladi va `back(..., xato=...)`. O'tgan vaqt rad etiladi, 1 daqiqagacha farqqa ruxsat bor. Muvaffaqiyatda `back("/reels", ok="Rejaga qo'shildi" + ogohlantirishlar)`.
  - `POST /reels/{id}/tahrir` (`matn, vaqt, turi`): faqat `rejada` holatida.
  - `POST /reels/{id}/hozir`: `publish_at = iso()`, `attempts = 0`. `POST /reels/{id}/qayta`: `xato` → `rejada`. Fayl yo'q bo'lsa xato chiqadi.
  - `POST /reels/{id}/bekor`: `rejada` → `bekor`, fayl o'chiriladi.
  - `POST /reels/{id}/qaror` (`qaror: chiqarildi|kerak_emas`).
  - `GET /reels-media/{token}.{ext}` (kirishsiz): `rejada` yoki `joylanmoqda` bo'lsa `FileResponse` (`video/mp4` yoki `video/quicktime`), aks holda 404.
  - Fon jarayoni: har aylanishda `await reel_scheduler.run_due()`, `tick % 60 == 5` da `check_trials()`, `tick % 360 == 10` da `cleanup_files()`. `lifespan` boshida (`AGENT_NO_BACKGROUND` bo'lmasa) `await reel_scheduler.recover_stuck()`.
- Sahifa ko'rinishi spec'dagi «Panel ko'rinishi» chizmasiga mos, mavjud `_ui.html` komponentlari bilan. Yuklash formasida `accept="video/mp4,video/quicktime"`, `datetime-local`, «Main / Trial» tanlovi. Har profil yonida «chegara: 2 000» ko'rinadi.

- [ ] **Step 1: Write the failing tests**: `TestClient` bilan, admin cookie mavjud testlardagi kabi olinadi.
  - `test_reels_page_renders`: GET `/reels` → 200, «Reels» bor.
  - `test_upload_rejects_without_public_url`.
  - `test_upload_saves_reel`: `probe_video` monkeypatch qilinadi va `(VideoInfo(10, 1080, 1920, "h264"), [])` qaytaradi. POST → bazada `rejada`, `publish_at` UTC'da to'g'ri, fayl `data/reels/` da bor.
  - `test_upload_too_large_rejected`: `MAX_UPLOAD_BYTES` monkeypatch qilinib 10 bayt qilinadi → xato, fayl qolmaydi.
  - `test_media_url_only_while_pending`: `rejada` → 200, `joylandi` → 404, noma'lum token → 404.
  - `test_cancel_deletes_file`.
- [ ] **Step 2: Run** testlarni. Expected: FAIL.
- [ ] **Step 3: Implement** marshrutlar, shablon, menyu va fon jarayoni.
- [ ] **Step 4: Run** `.venv/bin/python -m pytest -q`. Expected: PASS. Keyin lokal serverni ishga tushirib, `/reels` sahifasini brauzerda ochib, yuklash formasi va ro'yxatlar ko'rinishini tekshiring.
- [ ] **Step 5: Commit** — `git commit -m "Reels: panel sahifasi, ochiq video havolasi va fon jarayoni"`

---

### Task 6: Serverni sozlash va yuklash

**Files:** serverdagi `/etc/nginx/sites-available/chatagent.ilimbooks.uz`, `/var/www/chatagent/` (kod), ffmpeg paketi.

- [ ] **Step 1: Zaxira**: `/root/backups/chatagent-<sana>/` ga `app/`, `config/`, `.env` va nginx sayt fayli nusxalanadi.
- [ ] **Step 2: ffmpeg**: `apt-get install -y ffmpeg`. Tekshiruv: `ffprobe -version` chiqadi.
- [ ] **Step 3: Nginx**: chatagent saytida `client_max_body_size 100m;` qilinadi, `location /` ga `proxy_read_timeout 300s;` va `proxy_request_buffering off;` qo'shiladi. `nginx -t` OK chiqqandan keyin `systemctl reload nginx`. Faqat shu sayt fayli o'zgaradi.
- [ ] **Step 4: Kod**: o'zgargan fayllar (`app/*.py`, `app/templates/reels.html`, `app/templates/base.html`, `config/sozlamalar.yaml`) `install -o chatagent -g chatagent` bilan yuklanadi va `data/reels/` yaratiladi (egasi chatagent). Keyin `py_compile` va `systemctl restart chatagent`.
- [ ] **Step 5: Tekshiruv**:
  - `systemctl is-active chatagent` → `active`;
  - `curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8015/reels` → 303 (kirish so'raydi);
  - `curl ... /reels-media/yoq.mp4` → 404;
  - jurnalda `Traceback` yo'q.
- [ ] **Step 6: Haqiqiy sinov (egasi ruxsati bilan)**: haqiqiy reel joylashdan oldin egasidan qaysi profil va video ekanini so'rang. Trial reels akkauntda yoqilmagan bo'lsa, Instagram xato matni panelda ko'rinishi kerak.
