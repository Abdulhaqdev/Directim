# Reels rejalashtiruvchi — dizayn

Sana: 2026-12-18 · Holat: tasdiq kutilmoqda

## Maqsad va sabab

Egasi videolarni oldindan panelga yuklab qo'yadi va har biri uchun profil, matn, vaqt va turini (main yoki trial) belgilaydi. Server vaqti kelganda reelni o'zi joylaydi. Trial reellar obunachi bo'lmaganlarga ko'rsatiladi. Qaysi biri yaxshi ketganini egasi o'zi kuzatib o'tirmasligi uchun server ko'rishlarni sanaydi va profil chegarasidan oshganda Telegram'ga xabar beradi. Egasi ilovada bir bosishda reelni main'ga chiqaradi.

Instagram API trial reelni main'ga chiqara olmaydi (Meta hujjatlari, 2026-07-30 holatida: `MANUAL` faqat ilovada, IG Media'da faqat `comment_enabled` o'zgartiriladi). Shuning uchun chiqarishning o'zi qo'lda qoladi. Tizim esa qachon chiqarish kerakligini aytadi.

## Maqsadlar

- Panelda video yuklash: profil, matn, sana va soat (Toshkent vaqti), turi (main/trial).
- Vaqti kelganda avtomatik joylash va natijani Telegram'ga yuborish.
- Trial reellarning ko'rishlarini davriy o'qish (`total_views_count`).
- Ko'rishlar profil chegarasiga yetganda Telegram'ga reel havolasi bilan **bitta** xabar yuborish. Xabarda «✅ Chiqardim» va «❌ Kerak emas» tugmalari bo'ladi.
- Panelda «Main'ga chiqarish kerak» ro'yxati. Telegram ulanmagan bo'lsa ham ishlaydi.

## Maqsad emas

- Trial'ni avtomatik main'ga chiqarish yoki qayta joylash (C variant rad etilgan).
- Matnni AI bilan yozish, story yoki karusel joylash, joylangan reelni tahrirlash.
- Telegram orqali video yuklash, statistika dashbordi.

## Bo'lmasligi kerak (anti-maqsadlar)

- Reel noto'g'ri profilga yoki ikki marta joylanishi.
- Egasi belgilamagan vaqtda joylash.
- Instagram'dagi biror kontentni o'chirish.
- Direct va komment agentini sekinlashtirish yoki to'xtatish.

## Cheklovlar (tekshirilgan)

- Uchala profil tokenida `instagram_content_publish` bor. Limit 24 soatda 100 post, `content_publishing_limit` orqali o'qiladi.
- `total_views_count` joriy tokenlar bilan o'qiladi. `view_count` va `insights` ruxsatsiz.
- Trial reels akkaunt uchun yoqilganmi, noma'lum. Birinchi trial joylashda xato chiqishi mumkin, u aniq ko'rsatilishi kerak.
- Instagram videoni o'zi yuklab oladi. Video ochiq HTTPS havolada turishi kerak (`video_url`).
- Sayt Cloudflare orqali ishlaydi: bitta yuklash ≤ 100 MB. Nginx hozir `client_max_body_size 20m`.
- Serverda `ffprobe` yo'q. Diskda 26 GB bo'sh joy bor.
- Serverda Telegram hali ulanmagan. Eslatmalar bot ulanmaguncha faqat panelda ko'rinadi.

## Yondashuvlar

| Variant | Mazmuni | Tanlanmadi, chunki |
|---|---|---|
| **1. Chatagent ichida (tanlandi)** | Yangi jadval, panel sahifasi, mavjud fon jarayoniga ikki vazifa | — Instagram, Telegram, panel kirishi va server qayta ishlatiladi |
| 2. Alohida xizmat | Serverda alohida dastur | Tokenlar, Telegram va kirish takrorlanadi, ish ~2× ko'p |
| 3. Tayyor xizmat (Ayrshare va h.k.) | Joylash tashqarida, bizda faqat eslatma | Oylik to'lov, profillarni qayta ulash, trial reels qo'llab-quvvatlanishi noaniq |

Trial'dan main'ga o'tish uchun **B — Telegram eslatma** tanlandi (A — `SS_PERFORMANCE`, C — qayta joylash rad etilgan). Chegara **profil uchun bitta son**.

## Egasi tanlagan qarorlar

- Joylash chatagent ichida.
- Trial → main: ko'rishlar chegaraga yetganda Telegram eslatma, chiqarish ilovada qo'lda.
- Chegara: profil sozlamasida bitta son (`reels.trial_chegarasi`).

## Dizayn

### Ma'lumotlar

Yangi jadval `reels`:

| Ustun | Mazmuni |
|---|---|
| `id`, `account_id` | profil |
| `video_path`, `media_token` | diskdagi fayl va ochiq havola uchun tasodifiy token |
| `caption`, `kind` | matn; `main` yoki `trial` |
| `publish_at` | UTC ISO vaqt |
| `status` | `rejada` → `joylanmoqda` → `joylandi` / `xato` / `bekor` |
| `container_id`, `media_id`, `permalink`, `error` | Instagram natijasi |
| `views`, `views_at` | oxirgi o'qilgan ko'rishlar soni va vaqti |
| `alert_sent_at`, `decision` | eslatma vaqti; `chiqarildi` / `kerak_emas` / null |
| `created_at`, `published_at` | |

Profil sozlamasi (`config/sozlamalar.yaml`, yangi `reels:` bo'limi):

```yaml
reels:
  trial_chegarasi: 2000      # shuncha ko'rishga yetgan trial reel haqida eslatma
  kuzatish_kunlari: 7        # joylangandan keyin necha kun kuzatiladi
```

### Yuklash (panel → «Reels»)

- Forma: profil, video (mp4/mov, ≤ 95 MB), matn, sana-soat (Toshkent), turi. Video `data/reels/` ga saqlanadi.
- `ffprobe` bilan tekshiruv: davomiylik, kodek, o'lcham. Reels talablari Meta hujjatidan olinadi, quruvchi tekshiradi. Talabga mos kelmasa, yuklashda rad etiladi. 9:16 bo'lmasa, ogohlantirish chiqadi.
- `publish_at` o'tgan vaqt bo'lmasligi kerak. «Hozir joylash» tugmasi ham bor.
- Joylanmagan reelda vaqt, matn va turini o'zgartirish yoki bekor qilish mumkin.

### Joylash (fon vazifasi, har daqiqa)

1. `status='rejada' AND publish_at <= hozir` bo'lgan reellar olinadi. Har biri alohida asyncio vazifasida ishlaydi. Status darhol `joylanmoqda` ga o'tadi: bu ikki marta joylashdan himoya.
2. `content_publishing_limit` tekshiriladi. Limit to'lgan bo'lsa, `rejada` ga qaytadi va 30 daqiqaga suriladi.
3. `POST /{ig-id}/media`: `media_type=REELS`, `video_url=https://<PUBLIC_URL>/reels-media/<token>.mp4`, `caption`. Main uchun `share_to_feed=true`, trial uchun `trial_params={"graduation_strategy":"MANUAL"}`. `container_id` darhol bazaga yoziladi.
4. `GET /{container}?fields=status_code` har 15 soniyada, ko'pi bilan 15 daqiqa. `FINISHED` bo'lsa, `POST /{ig-id}/media_publish creation_id=…` chaqiriladi va `media_id` hamda `permalink` saqlanadi.
5. Natija Telegram'ga (profil guruhi) va panel jurnaliga yoziladi. Xato bo'lsa, status `xato` bo'ladi, Instagram xabari matni saqlanadi. Avtomatik qayta urinish bitta, 15 daqiqadan keyin. Keyin egasi paneldan qayta urinadi.
6. Server o'chiq bo'lib vaqt o'tib ketgan bo'lsa: kechikish 2 soatgacha bo'lsa, darhol joylanadi. Undan ko'p bo'lsa, joylanmaydi: `xato` («vaqti o'tdi»), egasiga xabar boradi.
7. Qayta ishga tushganda `joylanmoqda` holatida qolgan reellar `container_id` orqali tekshiriladi. Joylangan bo'lsa (`media_id` bor), takror joylanmaydi.
8. `/reels-media/<token>.mp4` faqat `rejada` yoki `joylanmoqda` holatida beriladi. Joylangandan 3 kun keyin fayl diskdan o'chiriladi.

### Trial kuzatuvi (fon vazifasi, har 60 daqiqada)

- `kind='trial' AND status='joylandi' AND decision IS NULL AND alert_sent_at IS NULL` bo'lgan va `kuzatish_kunlari` ichidagi reellar uchun `GET /{media-id}?fields=total_views_count` o'qiladi va `views` saqlanadi.
- `views >= trial_chegarasi` bo'lsa, Telegram'ga xabar boradi: «🚀 Trial reel 2 140 ko'rishga yetdi (chegara 2 000) — ilovada main'ga chiqaring», `permalink` bilan, tugmalar `reel:done:<id>` va `reel:skip:<id>`. `alert_sent_at` yoziladi, eslatma takrorlanmaydi.
- Tugmalar `handle_callback` dagi mavjud `kind:action:id` sxemasiga qo'shiladi. Ular `decision` ni yozadi va xabarni tahrirlaydi.
- Panelda «Main'ga chiqarish kerak» ro'yxati: chegaradan o'tgan va `decision` bo'sh reellar, xuddi shu ikki tugma bilan.

### Panel ko'rinishi (taxminiy)

```
Reels                                         [+ Video yuklash]
─ Main'ga chiqarish kerak (2) ───────────────────────────────
 @ilmbooks.uz  «Saodat asri…»  trial  2 140 / 2 000  [Ochish] [✅ Chiqardim] [❌]
─ Rejada (5) ────────────────────────────────────────────────
 20.12 09:00  @baraka.bay   main   «Yangi kolleksiya…»   [Tahrirlash] [Hozir] [Bekor]
─ Joylangan ─────────────────────────────────────────────────
 18.12 18:00  @ilmbooks.uz  trial  840 ko'rish · kuzatilmoqda
 17.12 12:00  @ilmbooks.uz  main   ✅ joylandi  [Ochish]
```

### Server o'zgarishlari

- Nginx: `client_max_body_size` 20m → 100m (`chatagent.ilimbooks.uz` sayti). Upload uchun `proxy_read_timeout` ko'tariladi.
- `apt install ffmpeg` (`ffprobe` uchun).

### Testlar

- `FakeIG` ga konteyner yaratish, holat va publish qo'shiladi. Testlar: vaqti kelgan reel joylanadi; vaqti kelmagani joylanmaydi; ikki marta joylanmaydi; xato holati va bitta qayta urinish; limit to'lgan; 2 soatdan ortiq kechikish.
- Kuzatuv: chegaradan past bo'lsa eslatma yo'q; chegarada bitta eslatma; tugmalar `decision` ni yozadi.
- Yuklash: hajm va format tekshiruvi, o'tgan vaqt rad etilishi.

## Quruvchiga qoldirilgan qarorlar

- Panel sahifasining aniq ko'rinishi (mavjud `_ui.html` komponentlari bilan).
- Meta reels video talablarining aniq raqamlari (hujjatdan).
- Fon vazifalarining ichki tuzilishi, migratsiya usuli (`db.py` dagi mavjud uslubda).

## Mening qarorlarim (egasi tekshirishi uchun)

1. «✅ Chiqardim / ❌ Kerak emas» tugmalari, chunki API chiqarilganini bilmaydi.
2. Telegram ulanmaganda ham panelda «Main'ga chiqarish kerak» ro'yxati bo'ladi.
3. Trial `MANUAL` bilan joylanadi: chiqarish qarori sizda qoladi, Instagram o'zi chiqarmaydi.
4. Kuzatuv joylangandan keyin 7 kun, har 60 daqiqada.
5. Kechikish 2 soatgacha bo'lsa joylanadi, ko'p bo'lsa joylanmaydi va xabar beriladi.
6. Xatoda bitta avtomatik qayta urinish (15 daqiqadan keyin).
7. Video ≤ 95 MB (Cloudflare chegarasi), joylangandan 3 kun keyin diskdan o'chiriladi.
8. Bitta reel bitta profilga joylanadi. Bir nechta profil uchun har biriga alohida yuklanadi.
9. Serverda nginx limiti 100 MB ga ko'tariladi va `ffmpeg` o'rnatiladi.
