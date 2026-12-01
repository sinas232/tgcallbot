<div dir="rtl">

# تاریخچهٔ تغییرات (Changelog)

این فایل مهم‌ترین تغییرات پروژه را به‌ترتیب نسخه فهرست می‌کند.
تاریخ‌ها شمسی و توضیحات فارسی هستند (اصطلاحات فنی به انگلیسی).

</div>

---

## «deploy کردم» ولی هیچ‌چیز نصب نشده بود (۱۴۰۵/۰۹/۱۰)

<div dir="rtl">

دو نقص که با هم یک توهم ساختند:

۱. گاردِ سفارشِ زنده فقط **داخل** پروسهٔ detached اجرا می‌شد. رد شدنش در شلِ
اپراتور هیچ چاپ نمی‌شد و کدِ خروجی `0` بود — یعنی «موفق». ۱ دسامبر ۱۶:۱۱
سفارش ۱۵۶۱ زنده بود، deploy رد شد، و یک ساعت با نسخهٔ قدیمی دیباگ کردیم.

۲. تأیید با `docker logs --tail 300 | grep -m1 "running commit"` بود؛ آن خط
فقط در استارتاپ نوشته می‌شود و روی کانتینری با ۲۲ ساعت آپ‌تایم در `--tail`
نیست. «خروجی خالی» به‌غلط «deploy نشده» خوانده شد.

اصلاح:

* `preflight()` (کانتینر + idle gate) در **فورگراند** قبل از detach اجرا
  می‌شود؛ رد = پیام + `exit 2`، و فرزندی اجرا نمی‌شود.
* `--wait N` واقعاً **بلاک** می‌کند تا حکمِ فرزند (`DONE`/`INCOMPLETE`/
  `REFUSED`/`ERROR`) روشن شود، ۳۰ خط آخر لاگ را چاپ می‌کند و با همان حکم
  خارج می‌شود. `--detach` رفتار قدیمی است.
* `--status` تازه اضافه شد: `StartedAt` + مارکرِ commit از **همان بوت** +
  HEAD در برابر origin.
* هیچ `tail -f` در هیچ پیام یا سندی باقی نماند (ratchet تست).

</div>

---

## `docker logs -f` ترمینالِ اپراتور را بست (۱۴۰۵/۰۹/۱۰)

<div dir="rtl">

دستورِ تحویل این بود:

```
docker logs -f --since 2m telegram_bot_container 2>&1 | grep -E "live=|…"
```

و ترمینال بسته شد. علت: `-f` **هیچ‌وقت برنمی‌گردد** — تا زنده‌بودن کانتینر
شل را نگه می‌دارد، و با افتادنِ سشنِ SSH ترمینال هم می‌رود. به ربات هیچ
آسیبی نمی‌زند (`docker logs` فقط می‌خواند)، ولی اپراتور در میانهٔ حادثه شلِ
خودش را از دست می‌دهد — و این نقصِ ابزار است، نه خطای اپراتور.

اصلاح:

* `tools/watch_voice.sh` — دیده‌بانِ **محدود**: با `--since` نظرسنجی می‌کند،
  فقط خطوطِ مربوط به voice را چاپ می‌کند، حکم می‌دهد و **خودش تمام می‌شود**
  (`--seconds`, `--since`, `--lines`, `--chat`, `--all`).
* هیچ `-f`/`--follow` در هیچ ابزار یا سندِ تحویل باقی نمانده؛ یک تست
  (`NoFollowRatchetTests`) جلوی برگشتنش را می‌گیرد و همان تست ۴ سندِ قدیمی و
  یک اسکریپتِ deploy را پیدا و اصلاح کرد.
* باگِ اولِ خودِ دیده‌بان هم گرفته شد: الگویِ چندخطی به grep یک شاخهٔ خالی
  می‌داد و **همهٔ** خطوطِ aiohttp را چاپ می‌کرد؛ الگو حالا یک‌خطی است و تست
  دارد.

</div>

---

## «مسیر سالم است ولی همین پروسه نمی‌تواند join کند» (۱۴۰۵/۰۹/۱۰ — سفارش ۱۵۶۱)

<div dir="rtl">

دو واقعیت که کنار هم گذاشته نشده بودند:

```
Order 1561: 8 consecutive waves joined ZERO accounts (live=0/39) …
Order 1561 failed; billable used=0.0 refunded=300000.0
bash tools/media_ab.sh → both runs joined (8.5s proxied, 1.2s direct)
```

همان اکانت ۱۵۶ که سفارش رویش TimeoutError می‌داد، در یک **پروسهٔ تازه**
فوراً join شد. نه اکانت مشکل داشت، نه هاست
(`udp_dns_ok=True udp_replies=3/3 warp_mtu=1280 zombies=0`).

یعنی دو احتمال، با دو درمانِ متفاوت:

* **وضعیتِ native داخلِ همین پروسه خراب است** (همان «ری‌استارت بزن درست
  می‌شود») → بازسازیِ درجا، بدون ری‌استارت.
* **همین چت join‌شدنی نیست** (کال بسته/جایگزین شده، لینک مرده) → گفتنِ
  صریح، و دست‌کشیدن.

اصلاح:

* `_discriminate_media_failure()`: اگر هاست **اندازه‌گیری‌شده** سالم باشد و
  بریکر چت باز شود → `reset_media_engines()` و مکث به
  `VOICE_MEDIA_ROT_RETRY_SECONDS` (۴۵s) کاهش می‌یابد تا همان چت روی موتورِ
  تازه دوباره امتحان شود.
* اگر **دوباره** سه اکانتِ دیگر همان‌جا timeout دادند، هاست دو بار تبرئه
  شده: پیام `That is the chat` + دستورِ دقیق
  `bash tools/media_ab.sh --chat -100…` (id از لاگ، بدون placeholder).
* بازسازی حداکثر هر ۵ دقیقه یک‌بار arm می‌شود (ضدِ حلقه).
* `media_ab.sh` در حالت «هر دو join شد» حالا می‌گوید این اجراها چتِ خودشان را
  انتخاب می‌کنند و **id چتِ همان سفارش** را از لاگ درمی‌آورد و دستورِ آماده
  چاپ می‌کند؛ اگر آن چت هم join شد ⇒ تفاوت، پروسهٔ در حال اجراست.
* `voice_health.sh` بخشِ «recent voice decisions» را نشان می‌دهد
  (`[MediaTransport]`/`[VoiceEngineReset]`/`[MediaOutage]`) — همان خطی که
  تنها جای لاگ‌ها حقیقت را می‌گفت.

</div>

---

## `udp_replies=0/3` را «inconclusive» صدا می‌زدیم (۱۴۰۵/۰۹/۱۰ — سفارش ۱۵۶۱)

<div dir="rtl">

لاگ واقعی، یک چت و سه اکانت و `live=0/39`:

```
[MediaTransport] chat=-1002320695800: join media transport failed on 3 DISTINCT accounts …
[MediaProbe] … udp_dns_ok=None udp_replies=0/3 warp_mtu=1280 zombies=1 … | Diagnostics inconclusive
Order 1561: wave 4 done (ok=0 fail=1 in 4s) | live=0/39 … ⏸pause
```

سه باگ در سه خط:

۱. **`None` یعنی «هیچ‌کدام از سه probe حتی نفرستاد».** هر سه
`OSError` دادند (هسته اجازهٔ send نداد — اینترفیس WARP هست،
`warp_mtu=1280` خوانده می‌شود، ولی مسیر نیست). این یک **اندازه‌گیری** است،
نه «نامعلوم». حالا: `udp_dns_ok=False` + `udp_error=send_failed` و حکم:
«kernel could not even SEND a UDP packet → `bash tools/warp_diag.sh --repair`».

۲. **بریکر سراسری به دو چت نیاز داشت.** یک سفارش = یک چت، پس هرگز باز
نشد: نه مکثِ سراسری، نه `data/media_outage.json` برای supervisor، و نه
`reset_media_engines()` — همان درمانی که دور قبل خودکار کرده بودیم.
حالا یک اندازه‌گیریِ هاست (`udp_dns_ok=False`) **به‌تنهایی** بریکر را باز
می‌کند: `MediaOutageBreaker.note_host_evidence()`.

۳. **canary به‌جای یک تلاش، یک موج کامل بود.** `gate_open()` می‌گذاشت یک
canary رد شود، ولی موتور موج `window` اکانت را استارت می‌کرد و همه جز
اولی فوراً «deferred» می‌شدند (کلاینت Pyrogram باز شده بود). حالا در حالت
outage پنجره به **۱** کاهش می‌یابد.

۴. `warp_diag.sh` وقتی `send_failed` می‌بیند صریح می‌گوید مشکل routing است
نه MTU (تا کسی دنبال درمان اشتباه نرود).

قاعده‌ای که از این به بعد نگه می‌داریم: **`None` فقط وقتی مجاز است که
واقعاً ندانیم. «نفرستاد» و «نرسید» دو واقعیتِ متفاوت‌اند و هر دو قابل
اندازه‌گیری.**

</div>

---

## probe جملهٔ «خراب است» را درست قبل از «Joined» چاپ می‌کرد (۱۴۰۵/۰۹/۱۰)

<div dir="rtl">

خروجی `tools/media_ab.sh` روی پروداکشن، با هر دو اجرا موفق:

```
  host: udp_dns_ok=True … | UDP egress works, so the media path fails elsewhere…
  manager _join_call → ok=True msg='Joined' (9.1s)
```

جملهٔ تشخیصی در **حالت سالم** هم چاپ می‌شد، چون شرطش فقط
`udp_dns_ok=True` بود. نتیجه: اپراتور یاد می‌گرفت به probe بی‌اعتماد باشد.

اصلاح:

* متنِ حالت سالم دیگر ادعای خرابی نمی‌کند؛ می‌گوید «این همان چیزی است که
  یک اجرای سالم هم نشان می‌دهد» و برای حکم، `tools/media_ab.sh` را نام می‌برد.
* توصیهٔ MTU قبلاً `ip link set … mtu 1280` بود — که **داخل این کانتینر
  کار نمی‌کند** (`Operation not permitted`, چون NET_ADMIN ندارد). حالا
  `bash tools/warp_diag.sh --repair` را می‌گوید و توضیح می‌دهد که اگر هسته
  اجازه نداد، MTU باید روی **هاست** ست شود.

</div>

---

## health گفت UNKNOWN در حالی که همه‌چیز سالم بود (۱۴۰۵/۰۹/۱۰)

<div dir="rtl">

`voice_health.sh` روی پروداکشن:

```
  3. egress (TCP/MTCP through the tunnel)
    verdict: UNKNOWN
    3b. api.telegram.org : reachable (HTTP 302)
    3c. media path … : udp_dns_ok=True warp_mtu=1280 zombies=0
```

علت: `warp_diag.sh` حکم را به‌صورت متن انسانی چاپ می‌کرد
(`VERDICT: the tunnel carries traffic (warp=on).`) و کدِ ماشینی
(`TUNNEL_UP`/`MEDIA_PATH_BROKEN`/…) را بیرون نمی‌داد، پس هر پارسر یک
توکن می‌خواست و هیچ نمی‌گرفت.

اصلاح:

* هر حکمِ `warp_diag.sh` حالا با کد شروع می‌شود:
  `VERDICT: TUNNEL_UP — the tunnel carries traffic (warp=on).`
* `voice_health.sh --fix` دیگر `--force` نمی‌زند: خودِ supervisor تصمیم
  می‌گیرد (probeهایش + فایلِ حکمِ ربات). قبلاً یک هشدارِ کاذب باعث
  reconnectِ تونلِ سالم می‌شد.
* تست: کدهای حکم باید واقعاً در اسکریپت چاپ شوند.

</div>

---

## «ری‌استارت که بزنی درست می‌شود» — پس همان کار را داخلِ خودِ ربات انجام بده (۱۴۰۵/۰۹/۱۰)

<div dir="rtl">

الگوی تکرارشونده: ساعت‌ها join با `TimeoutError` می‌میرد، شبکه اثباتاً سالم است
(`udp_dns_ok=True warp_mtu=1280 zombies=0`، `CONNECT ok` برای هر اکانت)، و
به‌محض ری‌استارت ربات همهٔ سفارش‌ها فوراً join می‌کنند.

ری‌استارت فقط یک چیز را عوض می‌کند که هیچ probeی نمی‌بیند: **وضعیت native
ntgcalls/ffmpeg داخل پروسه** (بعد از یک روز join/leave، زامبی‌ها، تسک‌های
لغوشدهٔ موج‌ها). `VoiceCallManager.reset_media_engines()` دقیقاً همان را
می‌کند:

* کلاینت‌های **بیکار** را می‌بندد و engineشان را دور می‌ریزد تا join بعدی
  یک engine تازه روی همان session بسازد؛
* اکانتی که **داخل کالاست** هرگز لمس نمی‌شود (حضور = چیزی که فروخته شده)؛
* cacheهای chat/call/presence و `_listener_bindings` پاک می‌شوند؛
* فقط یک reset هم‌زمان، هرگز exception نمی‌دهد، و نتیجه را عدد می‌دهد
  (`closed/skipped_live/failed`)؛
* خودکار از `MediaOutageBreaker` Trigger می‌شود: وقتی «قطعیِ سراسری media»
  باز شد، پیش از هر تلاش بعدی، stack رسانه در جا بازسازی می‌شود.

</div>

---

## join کار می‌کند — ولی گزارش «۰ اکانت داخل» دروغ بود (۱۴۰۵/۰۹/۱۰)

<div dir="rtl">

A/B واقعی روی پروداکشن:

```
RUN 1/2 با WARP  : manager _join_call → ok=True msg='Joined' (9.1s)
RUN 2/2 --direct : manager _join_call → ok=True msg='Joined' (1.2s)
group-call: listed=14 → listed=15        ← تلگرام اکانت را پذیرفت
OUR accounts inside this call: 0         ← و گزارش خودمان گفت هیچ‌کس داخل نیست
```

علت: آن شمارش، participant های تلگرام را با `telegram_accounts.user_id`
مقایسه می‌کرد؛ ولی آن ستون **id کاربرِ مشتری ربات** است (`uid=8`)، نه id
تلگرامیِ خودِ اکانت. پس خروجی‌اش همیشه صفر بود — یک تشخیص که فقط می‌تواند
صفر چاپ کند، دروغ است.

اصلاح: `prod_join_probe.py` فقط از زبانِ همان سشنی حرف می‌زند که در دست دارد
(`app.me.id` + `_is_in_voice_call(force_direct=True)`) و صریح می‌نویسد که
حضور ۳۹ اکانت را نمی‌توان از یک سشن فهمید. `match_accounts` (با همان فرض
غلط) deprecate شد.

نکتهٔ مهم‌تر: **همین A/B ثابت کرد مسیر media سالم است** — هم با تونل هم
بدون تونل join شد. پس آن سیلِ `TimeoutError` یک پنجرهٔ گذرا بود، نه یک باگ
دائمی.

</div>

---

## تونل TCP را حمل می‌کند ولی پای WebRTC را نه — مسیر media از تونل بیرون می‌رود (۱۴۰۵/۰۹/۱۰)

<div dir="rtl">

بعد از deploy و `--force` همهٔ probeها سبز بودند:

```
egress_supervisor --force → "healed in place — the media path answers again"
media_diag                → udp_dns_ok=True warp_mtu=1280 zombies=0 proxy_ok=True
```

ولی join واقعی هنوز `TimeoutError` می‌داد. یعنی هیچ probeی — DNS، MTU، TCP،
reconnect — این خرابی را نمی‌بیند: **WARP سیگنالینگ TCP را حمل می‌کند و
دست‌دادنِ UDP/DTLS را کامل نمی‌کند.**

دو ابزار اضافه شد:

* `tools/prod_join_probe.py --direct` — همان join واقعیِ production، ولی
  بدون SOCKS5. یک اکانت، دو اجرا (با تونل / بدون تونل) = پاسخ قطعی به این
  سؤال که مقصر تونل است یا چت/اکانت.
* `tools/media_route_direct.sh` — درمان: با `nsenter` به netns مشترکِ
  warp/bot می‌رود و برای محدوده‌های media تلگرام (`91.108.4.0/22`،
  `91.108.56.0/22`، `95.161.64.0/20`) یک `ip rule`+`ip route` در table ۱۰۰
  می‌گذارد تا از پل docker و uplink خود هاست بیرون بروند. **MTProto همان
  داخل WARP می‌ماند** (دلیل وجود پروکسی). پیش‌فرض `--dry-run`، با `--apply`
  و `--revert` و `--status`.
* `egress_supervisor.sh` گامِ اختیاری **rung 1b** گرفت:
  `EGRESS_MEDIA_ROUTE_APPLY=1` ⇒ وقتی reconnect تونل، media را برنگرداند،
  مسیر media از تونل بیرون برده می‌شود (عمداً opt-in، چون routing هاست را
  عوض می‌کند).

</div>

---

## دو چت، ۳۹ اکانت، یک TimeoutError — و هیچ بریکری که بگوید «هاست خراب است» (۱۴۰۵/۰۹/۱۰)

<div dir="rtl">

۲۹ نوامبر ۲۱:۳۳، سفارش‌های ۱۵۴۴ و ۱۵۴۵ هم‌زمان:

```
order 1544 → chat -1001595825412: join_transport_failed ... TimeoutError
order 1545 → chat -1001956513128: join_transport_failed ... TimeoutError
[VoiceNet] proxy=127.0.0.1:1080 reaches Telegram (SOCKS5 CONNECT ok)   ← هر اکانت
media_diag: udp_dns_ok=True warp_mtu=1280 zombies=0 proxy_ok=True      ← همه سبز
```

یعنی TCP/MTProto و اکانت‌ها سالم، فقط مسیر WebRTC/UDP به رلهٔ media تلگرام
بسته است. بریکر موجود **per-chat** بود: هر چت را جدا ۲۴۰ ثانیه می‌بست و
موج‌ها همان ۳۹ اکانت را یکی‌یکی به همان دیوار می‌فرستادند — `live=0/39` تا
این‌که ادمین دستی لغو کرد. هیچ‌جا نمی‌گفت «این خرابیِ هاست است، بس کن».

**`services/media_outage.py`** (جدید): بریکرِ سراسری که فقط با تأییدِ دوگانه
باز می‌شود — **۲ چتِ متفاوت** و **۳ اکانتِ متفاوت** در ۶۰۰ ثانیه با
transport-timeout. وقتی باز است هیچ join تازه‌ای زده نمی‌شود (بودجهٔ اکانت
دست‌نخورده)، جز **یک canary** هر ۹۰ ثانیه که برگشتنِ مسیر را با یک join
واقعی اثبات می‌کند؛ یک join موفق همه‌چیز را صفر می‌کند. مکث ۱۸۰s با هر
بازشدن دوبرابر تا ۹۰۰s. وضعیت در `data/media_outage.json`.

**`tools/egress_supervisor.sh`** آن فایل را می‌خواند: اگر تازه و `open` بود،
حتی وقتی همهٔ probeهای خودش سبزند، rung 1 (reconnect تونل) را می‌زند —
چون این تنها خرابی‌ای است که probeِ ساده نمی‌بیند. فلگ `--force` هم برای
همین حالت اضافه شد. rung 2 (بازسازی) برای این خرابی عمداً هرگز اجرا نمی‌شود.

نکتهٔ عملیاتی: `ip link set ... mtu` داخل `warp_container` با
«Operation not permitted» رد می‌شود (بدون NET_ADMIN) — MTU را ایمیج روی ۱۲۸۰
می‌گذارد؛ `warp_diag.sh` این را حالا به‌جای شکست، صریح گزارش می‌کند.

</div>

---

## TCP سالم بود، media مرده — و هیچ‌کس MTU را درمان نمی‌کرد (۱۴۰۵/۰۹/۱۰)

<div dir="rtl">

۳۰ نوامبر ۲۱:۳۳، سفارش‌های ۱۵۴۴ و ۱۵۴۵: هر اکانت
`[VoiceNet] proxy=127.0.0.1:1080 reaches Telegram (SOCKS5 CONNECT ok)` و بعد
هر join:

```
[VoiceJoinDiag] event=join_transport_failed presence=absent detail='TimeoutError'
[MediaTransport] join media transport failed (account=152, 1/3 distinct accounts)
[HostHealth] reaped 4 zombie child process(es) left by ffmpeg/ntgcalls
```

یعنی MTProto/TCP سالم و **WebRTC/DTLS (UDP)** مرده. علتِ کلاسیک: MTU تونل.
TCP با MSS clamping از MTU بزرگ رد می‌شود، ولی DTLS نمی‌شود و بی‌صدا drop
می‌شود — همان چیزی که `services/media_diagnostics.py` با
`WARP_SUSPICIOUS_MTU = 1420` و `WARP_SAFE_MTU = 1280` می‌شناسد، ولی تا امروز
فقط **خواندن** بلد بود، نه درمان.

**حالا:**

* `tools/warp_diag.sh` مرحلهٔ ۳ج را دارد: `media_diag.py` داخل ربات
  (`udp_dns_ok`, `warp_mtu`, `zombies`)؛ حکمِ `MEDIA_PATH_BROKEN` وقتی TCP
  سالم و media خراب است؛ و `--repair` اول **MTU را روی ۱۲۸۰ می‌گذارد**
  (`ip link set dev warp mtu 1280` داخل کانتینر warp)، بعد اگر لازم شد
  disconnect/connect — بدون هیچ ریاستارتی از ربات.
* `tools/egress_supervisor.sh` دیگر با `net_check` سبز اعلام پایان نمی‌کند:
  media را هم می‌پرسد، و برای این خرابی فقط rung 1 (MTU) را می‌زند —
  rung 2 (بازسازی) را عمداً رد می‌کند، چون کانتینرِ نو همان MTU معیوب را
  برمی‌گرداند.

</div>

---

## یک دروغِ کوچک در تشخیص: پورت ۴۴۳ تلگرام TLS نیست (۱۴۰۵/۰۹/۰۸ ز)

<div dir="rtl">

۱۳:۳۰: `net_check` می‌گفت `DC1 ok` و همان لحظه `warp_diag` می‌گفت
`DC1 443 via SOCKS5: FAILED (SSL routines::wrong version number)` — چون
پورت ۴۴۳ِ DCهای تلگرام **MTProto** حرف می‌زند، نه TLS؛ پس شکستِ handshake
یعنی «بایت از تلگرام آمد»، نه «مسیر بسته است».

حالا فقط خطاهای سطحِ انتقال (`unreachable`, `SOCKS5 request failed`,
`Connection timed out`, …) شکست شمرده میشوند و `wrong version number` /
`unexpected eof` / `Connection reset` یعنی CONNECT موفق. خروجی هم صریح شد:
`CONNECT ok (MTProto, not TLS)`.

</div>

---

## WARP ترافیک را حمل می‌کرد ولی تلگرام را می‌انداخت (۱۴۰۵/۰۹/۰۸ و)

<div dir="rtl">

۱۳:۲۳: `warp=on`، `colo=FRA`، `ip=104.28.207.215` — و همان لحظه
`DC1 unreachable` و همهٔ DCها timeout. یعنی تشخیصِ قبلی («تونل ترافیک را حمل
می‌کند») **گمراه‌کننده** بود، چون فقط از cloudflare می‌پرسید، نه از تلگرام.

`settings` جواب را داشت: `WARP tunnel protocol: MASQUE (HTTP/3)` — MASQUE
روی بعضی مقصدهای TCP (MTProto) ترافیک را می‌اندازد.

**حالا `warp_diag.sh`:**

* مرحلهٔ ۳ب اضافه شد: `api.telegram.org` و `DC1:443` **از داخل همان SOCKS5**؛
* حکمِ تازه `WARP_DROPS_TELEGRAM` برای همین حالت (نه «سالم»)؛
* `probe_trace` فقط وقتی موفق می‌شود که **تلگرام** جواب داده باشد، نه cloudflare
  — وگرنه روی همان خرابی اعلام پیروزی می‌کرد؛
* `--repair` برای این حکم اول `tunnel protocol set WireGuard` را می‌زند
  (disconnect/connect و اندازه‌گیری مجدد) و بعد endpointهای جایگزین.

</div>

---

## `warp_diag.sh`: تونل حالا دلیلِ مرده‌بودنش را می‌گوید (۱۴۰۵/۰۹/۰۸ ه)

<div dir="rtl">

بعد از `--restart-warp` ربات سالم بالا آمد ولی مسیر مرده ماند:
`greeting=ok`، `DC1 unreachable`، و direct برای هر پنج DC timeout. تا امروز
تنها توصیهٔ ما «دوباره recreate کن» بود. در واقع سه خرابیِ متفاوت همان یک
علامت را میدهند:

| علامت | علت | درمان |
|---|---|---|
| `greeting=ok` ولی هیچ DC نه | warp-cli وصل نیست | `warp-cli connect` |
| همان، با `registration missing` | ثبتِ دستگاه باطل شده | `registration new` + `connect` |
| `status=Connected` ولی `warp!=on` | endpoint بلاک/غیرقابل‌دسترس | endpoint جایگزین (2408/500/…) |

`tools/warp_diag.sh` این سه را از هم جدا میکند: حالتِ کانتینر و healthcheck،
`status`/`registration show`/`settings`، و یک trace **از داخل همان SOCKS5**
(`warp=on|off`) که تنها جوابِ صادق است. با `--repair` نردبان را می‌رود و بعد
از هر پله دوباره اندازه می‌گیرد (connect → registration new → endpointهای
جایگزین) و اگر همه شکست خورد صریح می‌گوید «WARP از این هاست بلاک است،
بازسازیِ بیشتر فایده ندارد».

`egress_supervisor.sh` هم rung 1 خودش را عمیق‌تر کرد: اول
`warp_diag.sh --repair`، بعد `warp_heal.sh`.

</div>

---

## ریشهٔ دیپلویِ ناتمام: entrypoint بی‌پایان منتظرِ postgres می‌ماند (۱۴۰۵/۰۹/۰۸ د)

<div dir="rtl">

`Dockerfile`: `python wait_for_db.py && python clock_guard.py && exec python main.py`

و در `wait_for_db.py`: `conn = await asyncpg.connect(dsn)` — **بدون هیچ
timeout**. وقتی نت‌نِس (همان تونلِ WARP) نمی‌تواند به postgres برسد، سوکت
بی‌پاسخ می‌ماند و فرآیند تا ابد همان‌جا می‌نشیند؛ نتیجه دقیقاً همان چیزی است که
در ۱۲:۵۷ دیدیم: کانتینر `Up` با `RestartCount=0`، لای ۱۰۵۴ بایتی، بدون
`running commit`، بدون `[LoopHeartbeat]`، بدون `/health` و بدون هندلرِ
`SIGUSR1` — و پیامِ دیپلوی فقط `INCOMPLETE`.

**حالا:**

* `wait_for_db.py`: هر اتصال **دو بار** کران‌دار است (`asyncpg.connect(timeout=…)`
  و `asyncio.wait_for`)، بودجهٔ کل `WAIT_FOR_DB_SECONDS` (۱۸۰)، هر تلاش
  لاگ می‌شود (`flush=True`)، و در پایان با صراحت می‌گوید «این مشکلِ دیتابیس
  نیست، نت‌نِس است» + دستورِ درمان؛ بعد `exit 2` تا `restart: always` دوباره
  تلاش کند — بهتر از سکوتِ ابدی.
* `redeploy_bot.sh`: در `INCOMPLETE` حالا **علت** را می‌گوید: اگر لاگ
  `Checking database connection` دارد و `running commit` ندارد ⇒ گیرِ
  `wait_for_db` (و هشدار: بازسازیِ تنهایِ ربات تا ابد حلقه می‌زند)؛ اگر
  `Instance lock` ⇒ backendِ زامبی؛ اگر خالی ⇒ مشکلِ خودِ image.

</div>

---

## یک بن‌بست: رباتِ hang‌شده هرگز نمی‌توانست خودش را نجات دهد (۱۴۰۵/۰۹/۰۸ ج)

<div dir="rtl">

بازسازیِ ۱۲:۵۷ یک واقعیتِ بد را نشان داد: ربات بالا آمد، دیگر هیچ لاگی نداد،
`/health` جواب نداد و `SIGUSR1` هم dumpی نداد (یعنی faulthandler هنوز نصب
نشده بود) — یعنی **hang در اوایلِ startup**. و در همان حالت:

* `voice_idle_gate` داخل همان کانتینر زندگی میکند؛ `--wait-idle 1800` سی
  دقیقه منتظر میماند و آخرش میگوید «STILL BUSY — nothing was restarted».
  یعنی همان حالتی که بیش از همه به recreate نیاز دارد، برای همیشه رد میشود.
* سوپروایزر هم پروبِ ناموفق را «حکم نیست» میدید و skip میکرد؛ برای همیشه.

**حالا:**

* `deploy_voice_fix.sh` قبل از gate یک سؤالِ کراندار میپرسد: «اصلاً میتواند
  python اجرا کند؟» (`dexec --timeout 30 … -c "print('alive')"`). اگر نه،
  سریع (exit 4) توضیح میدهد و مسیر را نشان میدهد؛ با `--force-hung` بدون
  gate بازسازی میکند و میگوید چرا.
* `egress_supervisor.sh` شمارندهٔ جدا دارد: `EGRESS_HANG_ROUNDS` (پیشفرض ۲)
  دورِ پیاپی که پروب اصلاً اجرا نمیشود = **HUNG، نه busy** ⇒ rung 1 (که
  بیفایده است) رد میشود و rung 2 با `--force-hung` میرود.

</div>

---

## دو هشدارِ دروغِ خودمان: doctor در ثانیهٔ ۱۶، و escalate که skip شد (۱۴۰۵/۰۹/۰۸ ب)

<div dir="rtl">

**۱) `bot_liveness_doctor.sh`** — دیپلوی تازه کانتینر را ساخته بود و doctor
۱۶ ثانیه بعد اجرا شد: هیچچیز روی ۸۰۸۰ گوش نمیداد و DB جواب نمیداد، پس
اعلام کرد «STUCK BEFORE THE WEB SERVER» — یعنی دقیقاً همان لحظهای که آدم
بیشتر از همیشه doctor را میزند، دروغِ اطمینانبخش. حالا اگر عمرِ کانتینر کمتر
از `DOCTOR_SETTLE_SECONDS` (۹۰) باشد، حکم `STARTING` است با شمارشِ معکوس، و
سوالِ gate/DB/egress اصلاً پرسیده نمیشود.

**۲) `egress_supervisor.sh --escalate`** — اگر یک roundِ تایمر در جریان بود،
`flock -n` باعث میشد دستورِ صریحِ اپراتور بیصدا skip شود. حالا `--escalate`
تا `EGRESS_LOCK_WAIT_SECONDS` (۱۸۰) منتظر میماند و بعد کار را انجام میدهد؛
roundهای پسزمینه همانطور کنار میروند تا صف نگیرند.

</div>

---

## egress دیگر ویژگیِ هاست است، نه اکانت — و تونل خودش را درمان می‌کند (۱۴۰۵/۰۹/۰۸)

<div dir="rtl">

**۱) `services/egress_guard.py`** — یک حکمِ مشترک: «آیا از این netns هیچ مسیری
به DC تلگرام هست؟» سفارش ۱۵۲۲ با تونلِ خراب، اکانت‌ها را یکی‌یکی سوزاند
(۱۵۳، ۱۴۹، ۱۲۴، ۱۲۰، ۱۱۹ …) و هر کدام ۳۰ ثانیه بعد با همان خطِ
`[VoiceNet] no egress path` مردند. حالا اولین شکستِ واقعی، حکم را به گارد
می‌دهد؛ بقیهٔ موج‌ها بی‌آنکه اکانتی را لمس کنند منتظرِ *مسیر* می‌مانند. گارد
fail-open است: اگر خودِ probe خراب باشد، هیچ buildی متوقف نمی‌شود.

**۲) موتورِ join** — وقتی مسیر مرده است: هیچ اکانتی start نمی‌شود، هیچ
attempt budgetی خرج نمی‌شود، یک خط لاگ به‌ازای هر دوره («join waves PAUSED»)،
و اگر `EGRESS_UNSERVED_ABORT_SECONDS` (پیش‌فرض ۹۰۰) بگذرد و هنوز کسی سرو
نشده باشد، build با `build_abort_reason=EGRESS_DEAD` تمام می‌شود تا همان مسیرِ
لغو، پیش‌پرداختِ استفاده‌نشده را برگرداند — نه اینکه ساعتی برای هیچ حساب شود.

**۳) `tools/egress_supervisor.sh`** — نردبانِ درمان، کم‌خراب‌ترین اول:
(الف) `warp-cli connect` درجا داخل `warp_container` (ربات و تماس‌های زنده
دست‌نخورده)، (ب) و فقط اگر چند دوره مرده ماند **و** `voice_idle_gate` گفت
IDLE: `deploy_voice_fix.sh --apply --restart-warp --wait-idle … --detach`
یعنی بازسازیِ تونل و ربات با هم (هرگز warp تنها، چون ربات netns او را
قرض گرفته). بازسازی حداکثر هر ۳۰ دقیقه یک‌بار، و اگر `logs/.redeploy.lock`
دستِ یک دیپلوی باشد، مسابقه نمی‌دهد.

**۴) `tools/install_egress_watchdog.sh`** — همان نردبان را روی
`systemd timer` هر ۲ دقیقه می‌گذارد؛ این تفاوتِ «وقتی خراب شد درستش
می‌کنیم» و «خراب نمی‌ماند» است.

**۵) یک باگِ latent** — اگر build پیش از پایانِ اولین تکرارش تمام می‌شد
(لغو، یا abortِ بالا)، گزارشِ shortfall با `NameError: joined_ids` می‌مرد،
بعد از اینکه سرنوشتِ سفارش قبلاً تعیین شده بود.

</div>

---

## دیپلوی: یک قفل، و پذیرشِ uutils (۱۴۰۵/۰۹/۰۷ د)

<div dir="rtl">

**۱) قفلِ تک‌اجرایی** — `tools/redeploy_bot.sh`: در ۰۷:۱۴Z دو بار پشتِ سرِ هم
اجرا شد (دو paste، ۱۱ ثانیه فاصله) و **هر دو** کانتینر را recreate کردند، درست
وقتی سفارش ۱۵۰۳ داشت شروع می‌شد. idle gate این مسابقه را نمی‌بیند (هر اجرا
جدول را می‌پرسد و لحظه‌ای «IDLE» می‌گیرد)، ولی `flock` روی
`logs/.redeploy.lock` آن را می‌بیند: اجرای دوم با `REFUSED: another redeploy
already holds …` و کد ۲ برمی‌گردد و به کانتینر دست نمی‌زند.

**۲) `tail -40` روی این سرور خطاست** — Ubuntu 26.04 از uutils استفاده می‌کند و
شکل قدیمیِ عددی را رد می‌کند (`error: unexpected argument '-4' found`). دو
کمک‌ابزارِ خودمان هم همین را داشتند: `head -1` در `deploy_voice_fix.sh` (که
container id را تعیین می‌کند و می‌توانست خالی بماند) و `tail -16` در
`warp_heal.sh`. همه `-n` شدند و `tests/test_shell_portability.py` از تکرارش
جلوگیری می‌کند.

</div>

---

## ضربانِ حلقه + کران‌دار کردنِ مسیرِ «ادامه پس از بسته‌شدن کال» (۱۴۰۵/۰۹/۰۷ ج)

<div dir="rtl">

**۱) ضربانِ حلقه** — `services/loop_heartbeat.py`: هر `LOOP_HEARTBEAT_SECONDS`
(پیش‌فرض ۶۰) یک خط از **داخلِ** حلقه:

```
[LoopHeartbeat] tick=1417 up=85020s gap=60s
```

خواندنش ساده است: `gap≈60` یعنی حلقه می‌چرخد؛ **یک** خط با `gap=18000s` یعنی
حلقه پنج ساعت خوابیده و حالا برگشته (خودِ تیک، کالبدشکافیِ حادثه است)؛ و
**هیچ خطی** یعنی برنگشته و استکِ `[LoopWatchdog]` باید بگوید کجا گیر کرده.
قبل از این، «کاری نبوده» و «کاری نمی‌تواند بشود» در `docker logs` یکسان
به‌نظر می‌رسیدند — و اثباتِ قفلِ ۱۴۰۵/۰۹/۰۷ فقط با یک probe دستی ممکن بود.

**۲) کران‌دار کردنِ await‌های مسیرِ دکمهٔ «ادامه»** — `helpers/bounded.py`:
دو خطِ آخرِ قبل از سکوتِ پنج‌ساعته از `chat_closed_decision_callback` بود و
**جملهٔ بعدیِ** همان تابع یک `query.edit_message_text` **بی‌کران** است. اینکه
همان صدا زدن حلقه را قفل کرده باشد اثبات نشده، ولی awaitِ بی‌کران در یک
هندلرِ دکمه به‌هرحال یک سوراخ است (مشتری رسید نمی‌گیرد و گفتگو تمام نمی‌شود).
حالا `get_user`، `get_order` و رسیدها با `bounded(...)` و مهلتِ ۲۰ ثانیه
اجرا می‌شوند و در صورت تایم‌اوت یک `[Bounded] ... timed out` در لاگ می‌ماند.
**مسیرِ تسویه (`settle_chat_closed_order`) عمداً بی‌کران ماند**: عودتِ نصفه
بدتر از عودتِ کند است.

</div>

---

## لاگ نباید ربات را بخواباند + چرخشِ لاگِ کانتینر (۱۴۰۵/۰۹/۰۷ ب)

<div dir="rtl">

**شاهدِ بعدی (۰۶:۱۸ و ۰۶:۴۰ UTC):**

```
driver=json-file   file: 31880485 bytes, mtime 2026-11-28 06:12
-> /health on 8080: NO ANSWER (5s timeout)      ← حلقه قفل بود (اثباتِ قطعی)
ORDER 1501: started_at=2026-11-27 20:58:52 duration=60m  blocks_restart=no
```

و یک **تصحیحِ مهم** (۰۶:۴۰): حدسِ اولِ من که «`docker logs` فایل را نمی‌تواند
بخواند» **غلط** بود — `docker logs` جریان‌ها را جدا می‌کند و لاگِ پایتون روی
**stderrِ کانتینر** است، پس CLI آن را به stderrِ خودش می‌فرستد؛ اسکریپت من با
`2>/dev/null` آن را «خطا» دیده بود. لاگ همیشه خوانا بود. شاهدِ واقعیِ قفل این
بود: بینِ ۰۱:۰۸:۳۰ و دامپِ ۰۶:۱۲:۵۹ **هیچ خطی** نوشته نشد، و `/health` تایم‌اوت
داد. (این باگ در ۲۹fe8bf و کامیتِ بعدی رفع شد و تستِ رگرسیون دارد.)

با این حال همان اصلِ حفاظتی معتبر است: نوشتنِ هر خطِ لاگ روی **همان حلقهٔ
asyncio** انجام می‌شود که `/start` و تایمرها را می‌گرداند؛ اگر خطِ لاگ گیر کند
(پایپِ پر، نویسندهٔ dockerd قفل، دیسکِ کند) همان `logger.info(...)` کل ربات را
برای همیشه می‌خواباند؛ بدون کرش، بدون لاگ، با `docker ps` سالم.

**فیکس‌ها:**

* `services/log_pipeline.py` (تازه): هندلرهای واقعی به یک **نخِ پس‌زمینه**
  منتقل می‌شوند و ریشهٔ logging یک `QueueHandler` با **صفِ کران‌دار** می‌گیرد.
  صفِ پر ⇒ رکورد **حذف** می‌شود و شمرده (`state()["dropped"]`)، هرگز منتظر
  نمی‌ماند. `handleError` هم دور زده شده، چون آن خودش روی stderr می‌نویسد و
  همان دام را برمی‌گرداند.
* `docker-compose.yml`: `logging.options.max-size/max-file` برای کانتینر ربات
  (`BOT_LOG_MAX_SIZE=50m`, `BOT_LOG_MAX_FILE=5`) تا فایل هرگز به ۳۱.۸MB نرسد و
  `docker logs` همیشه خوانا بماند.
* `loop_watchdog`: گزارشِ قفل، علاوه بر لاگ، در **`logs/loop_stall.log`** روی
  بایند‌ماتِ هاست هم نوشته می‌شود (`LOOP_STALL_FILE`). یعنی وقتی `docker logs`
  خوانا نیست، شاهد از دست نمی‌رود — درسِ همین حادثه.
* doctor: با `init: true`، **PID 1 تینی است نه ربات** (تینی همیشه در
  `do_sigtimedwait` است و هیچ اطلاعاتی از ربات نمی‌دهد). حالا پروسهٔ ربات را از
  `cmdline` (شاملِ `main.py`) پیدا می‌کند و اگر چنین پروسه‌ای نبود، صریح می‌گوید
  «پروسهٔ ربات نیست، فقط init زنده است».

**نتیجهٔ عملیاتیِ حادثه:** سفارش ۱۵۰۱ ساعت ۲۰:۵۸:۵۲ شروع شده بود با ۶۰ دقیقه
⇒ پنجرهٔ پولی‌اش ۸ ساعت پیش تمام شده بود؛ ری‌استارت چیزی زنده‌ای را نکشت و
ربات با `Order 1501: interrupted by restart with no paid time left — closed`
آن را بست.

</div>

---

## نگهبانِ حلقهٔ رویداد: «Up ولی مرده» دیگر بی‌صدا نمی‌ماند (۱۴۰۵/۰۹/۰۷)

<div dir="rtl">

**حادثه:** کانتینرِ ربات ۲۳ ساعت `Up` بود، ولی لاگ در `01:08:30` تمام شده بود —
پنج ساعت هیچ خطی، هیچ تایمری، هیچ `live=`، و `/start` بی‌جواب. سفارش ۱۵۰۱
(`live=39/39`، چت بسته و بعد reopen شده) وسطِ تایمر یخ زده بود. `docker logs`
هم هیچ `Conflict`/`NetworkError` نداشت: پروسه **زنده** بود و **حلقهٔ asyncio
قفل** شده بود. تا امروز، چنین حالتی از بیرون از «سالم» قابل تشخیص نبود — چون
`docker ps` فقط می‌گوید پروسه هست، نه این‌که کاری می‌کند.

**فیکس:**

* `services/loop_watchdog.py` (تازه): یک **نخِ daemon** هر
  `LOOP_STALL_PROBE_SECONDS` ثانیه یک callback ساده را با
  `loop.call_soon_threadsafe` داخل حلقه می‌گذارد. اگر callback اجرا نشود، حلقه
  قفل است — و نخِ نگهبان (که خودش قفل نیست) استکِ **همهٔ نخ‌ها** و آخرین فهرستِ
  تسک‌های asyncio را در یک بلوکِ `CRITICAL` چاپ می‌کند. یعنی برخلاف `SIGUSR1`،
  لازم نیست اپراتور در همان لحظه دُمِ لاگ را بگیرد و خوش‌شانس باشد.
* اتصال در `main.py` **قبل از** `loop.run_until_complete(main_loop())`، پس
  قفل‌شدن در مسیرِ راه‌اندازی هم دیده می‌شود. اگر خودِ نگهبان خطا بدهد فقط
  `logger.warning` می‌شود؛ شروعِ ربات هرگز به آن وابسته نیست.
* `LOOP_STALL_RESTART_SECONDS=600` (پیش‌فرض `0` = هرگز): اگر حلقه این مدت قفل
  بماند، پروسه با `exit(1)` می‌میرد تا Docker ری‌استارتش کند؛ سفارش‌های در حال
  اجرا با **زمانِ باقی‌مانده** ادامه می‌یابند. پیش‌فرض عمداً خاموش است تا
  ری‌استارتِ خودکار ناخواسته هیچ سفارشی را قطع نکند.
* قفلِ تک‌نمونه (`flock`) داخل `main_loop` از `time.sleep(30)` به
  `await asyncio.sleep(30)` تغییر کرد: نمونهٔ دومی که منتظرِ قفل بود، **کلِ**
  حلقه را می‌خواباند و دقیقاً همان حالتِ «Up ولی مرده» را می‌ساخت.

**تشخیصِ فوری از هاست:** `bash tools/bot_liveness_doctor.sh` (فقط‌خواندنی) چهار
حالت را از هم جدا می‌کند: `ALIVE` / `FROZEN EVENT LOOP` (با نامِ همان فریمی که
قفل شده) / `QUIET but IDLE` / `NOT RUNNING` (کرش/کرش‌لوپ، با `RestartCount`).
تنها سیگنالی که می‌فرستد `SIGUSR1` است (استک چاپ می‌کند، پروسه را نمی‌کشد) و
هیچ ری‌استارت/نوشتنی انجام نمی‌دهد؛ همهٔ فراخوانی‌های docker با `timeout` بسته
شدهٔ‌اند. سفارش‌های در حال اجرا را هم از جدولِ `orders` می‌خواند
(`voice_idle_gate.py`) تا «الان ری‌استارت امن است؟» حدس نباشد.

**خواندنِ گزارش:** خطِ اول می‌گوید چقدر قفل بوده؛ بلوکِ `--- thread stacks ---`
می‌گوید **کجا**. اولین استکی که در `_monitor` نیست، همان کوروتینی است که
بلوکه شده (DNS، `requests`، `sqlite3`، I/O فایل، یا قفلی که وسطِ `await` گرفته
شده). چهار کلید در `.env.example` مستند شده‌اند.

</div>

---

## ویس: لینکِ منقضی، «خرابیِ مسیر مدیا» نیست (۱۴۰۵/۰۸/۳۰ ج)

<div dir="rtl">

**شاهد از سرویسِ زنده (سفارش ۱۴۳۰، ۲۱ نوامبر ۰۰:۵۸):** هر اکانت با خطای قطعیِ
تلگرام رد می‌شد:

```
Order 1430: account 134 attempt 1 failed (Telegram says:
    [400 INVITE_HASH_EXPIRED] - The invite link i); retry in 48s
...
Order 1430: 8 consecutive waves joined ZERO accounts (live=0/10).
    This is a transport/media-path failure, not an account problem ...
Order 1430 failed; billable used=0.0 refunded=200000.0 (atomic)
```

**دو باگ:**
۱) `INVITE_HASH_EXPIRED` در هیچ دسته‌ای نبود، پس «گذرا» حساب می‌شد و بیلد
۸ موج (و ۸ اکانتِ سالم) را سوزاند تا واتچ‌داگِ «صفر-ورود» بالاخره متوقفش کند.
۲) پیامِ پایانی تقصیر را گردنِ **مسیر مدیا/UDP** می‌انداخت؛ در حالی که تونل سالم
بود و مشکل، لینکِ دعوتِ منقضی بود. اپراتور دنبالِ عیبِ بی‌ربط می‌رفت.

**فیکس:** دستهٔ جدید `OUTCOME_LINK_DEAD` برای `INVITE_HASH_EXPIRED/INVALID/EMPTY`,
`CHANNEL_PRIVATE`, `CHANNEL_INVALID`. با اولین برخورد، بیلد **فوراً** تمام می‌شود
(`build_abort_reason=INVITE_LINK_DEAD`)، اکانت‌ها نه بن می‌شوند نه بودجه‌شان
می‌سوزد، و مسیرِ تسویهٔ اتمیکِ همیشگی عودتِ پیش‌پرداخت را انجام می‌دهد. اگر
سرویس از قبل زنده باشد (`live>0`) لینکِ مرده آن را نمی‌بندد: شمارش پیش از خروج
از حلقه از موتور بازخوانی می‌شود.

**تست:** ۵ تست در `tests/test_telegram_system_failures.py` (فقط یک اکانت سوزانده
می‌شود، بن نمی‌شود، برین pause نمی‌خورد، و سرویسِ زنده بسته نمی‌شود).

</div>

---

## استقرار: سفارشی که سرویس نمی‌شود نباید جلوی دیپلوی را بگیرد (۱۴۰۵/۰۸/۳۰ ب)

<div dir="rtl">

در گیتِ پنجرهٔ خالی، هر سفارشِ `status=running` «مشغول» حساب می‌شد. سفارشِ
۱۴۳۰ با `started_at = NULL` (یعنی هنوز در مرحلهٔ ورود، `live=0`، عملاً هیچ
سرویسی در جریان نبود) همان دیپلویی را بلاک می‌کرد که فیکسش بود؛ در همان حال
سفارشِ ۱۴۲۸ ثانیه‌شماری می‌کرد.

**فیکس:** `order_blocks_restart()` حالا فقط سفارشی را بلاک‌کننده می‌داند که
**واقعاً در حال سرویس** است: `started_at` دارد و پنجرهٔ پرداختی‌اش تمام نشده.
سفارشِ در حالِ ورود (`started_at=NULL`) و سفارشِ تمام‌شده بلاک نمی‌کنند.

**نکتهٔ مهم که ری‌استارت را بی‌خطر می‌کند:** در `main.py` بازیابیِ سفارش‌ها
وجود دارد؛ بعد از هر ری‌استارت، سفارش‌های `running` با **زمانِ باقی‌مانده**
از سر گرفته می‌شوند و به مشتری هم اطلاع داده می‌شود که زمانِ ورودِ مجدد رایگان
است و از سفارش کم نمی‌شود. پس `--recreate` یعنی «همین حالا» با هزینهٔ ~۱–۲
دقیقه قطعیِ سشن‌ها، نه از دست رفتنِ زمانِ پرداخت‌شده.

**تست:** ۵ تست در `tests/test_voice_idle_gate.py` برای قاعدهٔ بلاک‌کردن.

</div>

---

## ویس: حکمِ «پروکسی مرده» دیگر برای همیشه قفل نمی‌شود (۱۴۰۵/۰۸/۳۰)

<div dir="rtl">

**شاهد از سرویسِ زنده (۲۱ نوامبر ۰۰:۲۹):** سفارشِ ۱۴۲۸ روی `live=10/10` بود ولی
`native_binding={'present': 5, 'missing': 5}` و سفارشِ ۱۴۲۹ در `live=0` می‌ماند:

```
pyrogram ... ERROR - Proxy connection failed: ProxyError 503 Service Unavailable
[VoiceClient] acc=126 opening via DIRECT (no proxy)
[VoiceClient] acc=126 start failed via DIRECT: TimeoutError
[JoinBrain] wave failed on Telegram-side errors ... check media/UDP path
```

**علتِ اصلی (دو لایه):**
۱) تونلِ WARP قطع شده بود: پروکسیِ SOCKS5 کانتینرِ warp به‌جای تونل،
`503 Service Unavailable` می‌داد — و «مسیرِ DIRECT» روی این هاست از داخلِ TUN کار
نمی‌کند، پس هر کلاینتِ نو ۲۰ ثانیه تایم‌اوت می‌خورد.
۲) **باگِ کد:** اولین شکستِ پیش‌بررسی، `_disable_voice_proxy()` را صدا می‌زد که
«پروکسی مرده» را **تا آخرِ عمرِ پروسه** قفل می‌کرد. پس حتی بعد از بازگشتِ تونل،
همهٔ کلاینت‌های بعدی با `opening via DIRECT (no proxy)` باز می‌شدند و سفارش‌های
تازه در `live=0` گیر می‌کردند.

**فیکس:** حکمِ مرده‌بودن حالا **انقضا** دارد (`VOICE_PROXY_REENABLE_SECONDS`،
پیش‌فرض ۱۲۰ ثانیه) و پروکسی دوباره تست می‌شود؛ همچنین شکستِ خودِ DIRECT فوراً
همان حکم را باطل می‌کند. خطِ لاگ هم دیگر «no proxy» نمی‌گوید و علت را می‌آورد:
`opening via DIRECT (proxy 127.0.0.1:1080 DEAD: ProxyError 503 ...)`.

**ابزارِ تعمیر بدونِ کشتنِ سفارش:** `tools/warp_heal.sh` وضعیتِ کانتینرها را
چاپ می‌کند، تونل را با همان چکِ compose (`warp=on` از طریق SOCKS5) اثبات می‌کند،
در صورتِ خرابی `warp-cli connect` می‌زند — **بدونِ ری‌استارتِ ربات** — و در پایان
`tools/net_check.py` را داخلِ ربات اجرا می‌کند. اگر تونل در جا برنگشت، فقط
دستورِ امنِ `--restart-warp --wait-idle` را پیشنهاد می‌دهد.

**تست:** ۵ تستِ جدید در `tests/test_voice_proxy_failopen.py` (انقضای حکم،
بازپروب، باطل‌شدن با شکستِ DIRECT، متنِ لاگ) و ۶ تست در
`tests/test_warp_heal.py` (اسکریپت هرگز کانتینر را ری‌استارت نمی‌کند).

</div>

---

## ویس: ترمیمِ مدیا وقتی لیستِ حاضران خوانده نمی‌شود (۱۴۰۵/۰۸/۲۰ ج)

<div dir="rtl">

**شاهد از سرویسِ زنده (سفارشِ ۱۳۵۷، ۴۰/۴۰، ۶۰ دقیقه):**
`native_binding={'present': 38, 'missing': 2}` و در
`tools/voice_incident_summary.py` عددِ `media_presence_unknown=47` در حالی که
`media_restored=0` بود؛ یعنی بایندینگِ مدیای دو اکانت تا آخرِ کال برنگشت و
هیچ تلاشی هم نشد.

**علت:** شاخهٔ «حضور نامعلوم» مانیتور (`media_alive=False` و لیستِ حاضران
ناخوانا) فقط لاگ می‌کرد؛ نردبانِ ترمیم فقط از شاخهٔ `present is True` صدا زده
می‌شد، پس یک سیگنالِ قطعیِ موتور بی‌پاسخ می‌ماند.

**فیکس:** همان شاخه هم `_schedule_media_restore(..., presence_unknown=True)`
را صدا می‌زند: تلاشِ اول فقط `play()` (L1) — بدونِ `LeaveGroupCall` تا وقتی
حضور تأیید نشده — و اگر شکست خورد، تلاشِ بعدی (۲۵ ثانیه بعد) نردبانِ کامل
(leave + rejoin + در صورتِ لزوم rebuild) را می‌رود. حضور پایین نمی‌آید، اسلات
حذف نمی‌شود، سقفِ ۳ شکست و مکثِ ۱۰ دقیقه‌ای پابرجاست.

**تست:** سه تست در `tests/test_voice_session_stability.py` (ترمیم هنگامِ
نامعلوم‌بودنِ لیست، L1-only در تلاشِ اول، و حفظِ رفتارِ فوری برای ghost-media
تأییدشده) + یک تستِ محیط‌مستقل در `tests/test_updates_guard.py`.

**استقرارِ بی‌خطر (بدون کشتنِ سفارشِ زنده):** `tools/voice_idle_gate.py` از
جدولِ `orders` جواب می‌دهد «همین حالا سفارشی در حال اجراست یا نه» (کدِ خروج
۰=آزاد، ۳=مشغول، ۲=نامعلوم و در همه حال‌ها «مشغول» فرض می‌شود) و
`tools/deploy_voice_fix.sh --wait-idle N` تا N ثانیه منتظر پنجرهٔ خالی می‌ماند و
اگر مشغول بماند **هیچ ری‌استارتی انجام نمی‌دهد** (کد ۳).

</div>

---

## ویس: علتِ live=0 پیدا شد — پروکسیِ SOCKS5 مُرده (۱۴۰۵/۰۸/۲۰ ب)

<div dir="rtl">

**علت:** در استقرار، `USE_PROXY=true` با `SOCKS5_HOST=payproxy` و
`SOCKS5_PORT=8888` تنظیم شده بود. `payproxy` کانتینرِ tinyproxy **HTTP** برای
درگاه‌های پرداخت است، نه SOCKS5. پس هر کلاینتِ ویس تا ۲۰ ثانیه در
`Connecting ... via SOCKS5Proxy` می‌ماند و `TimeoutError` می‌داد: هیچ اکانتی به
`play()` نمی‌رسید و سفارش‌ها ساعت‌ها `live=0` می‌ماندند. پروبِ بدون‌پروکسی
همان چت را در ۱٫۹ ثانیه join کرد؛ پس مسیر مدیا و خودِ کال سالم بودند.

- **فیکسِ فوری (سرور):** `USE_PROXY=false` و `--force-recreate` در پنجرهٔ بی‌سفارش.
- **فیکسِ کد:** preflight پروکسی قبل از ساختِ کلاینت + fail-open به اتصال مستقیم
  با خطِ `CRITICAL` (مگر `VOICE_PROXY_REQUIRED=true`)؛ تلاشِ دوباره بدونِ پروکسی
  وقتی `start()` با خطای اتصال بیفتد (با اثباتِ بسته‌شدنِ کلاینتِ قبلی تا کلید
  قرنطینه بماند)؛ `proxy=ok|DEAD|off` در `[MediaProbe]` و `tools/media_diag.py`.
- **ابزار:** `tools/prod_join_probe.py` (مسیرِ واقعیِ `VoiceCallManager`، حالتِ
  `--presence-only`) و `tools/join_probe.py` (شناسهٔ عددی، `--list-voice-chats`).
- **دو دامِ باقی‌مانده:** `.env` چند خطِ `USE_PROXY` داشت (`export USE_PROXY=true`
  بعد از خطِ `false`) ⇒ `tools/fix_env_proxy.py` همه را نرمال می‌کند؛ و
  پیش‌بررسیِ TCP پروکسیِ HTTP را «سالم» می‌دید ⇒ حالا احوال‌پرسیِ واقعیِ SOCKS5
  (`probe_socks5`) انجام می‌شود و `proxy=ok` دیگر دروغ نمی‌گوید.
- **استقرار یک‌مرحله‌ای:** `tools/deploy_voice_fix.sh` (dry-run پیش‌فرض،
  `--apply`، `--recreate` فقط در پنجرهٔ بی‌سفارش) + `tools/fix_env_proxy.py`.
- **چرا هنوز `live=0` بود:** پیش‌بررسیِ TCP پروکسیِ HTTP را سالم می‌دید،
  `.env` چند خط `USE_PROXY` داشت، و گیتِ «اثباتِ بسته‌شدن» تلاشِ دوبارهٔ مستقیم را
  برای کلاینتی که هرگز وصل نشده بود **بلاک** می‌کرد (`client init error:
  TimeoutError` در ۲۱:۴۳). هر سه رفع شد؛ هر ساختِ کلاینت حالا خطِ
  `[VoiceClient] acc=… opening via …` دارد.
- **مقدارِ درست `USE_PROXY=true` + `127.0.0.1:1080` است، نه `false`.** با
  `false` کلاینت‌ها از تونل WARP مستقیم می‌روند و همان‌جا هم timeout می‌دهند
  (`[VoiceClient] acc=142 start failed via DIRECT: TimeoutError`). مسیرِ ویس در
  این استقرار از SOCKS5 خودِ کانتینر warp می‌گذرد.
- **override قطعی:** چون مقدارِ مؤثر از `.env` نمی‌آمد، اسکریپت
  `docker-compose.voicefix.yml` را می‌سازد (بر فایل پایه و `env_file` اولویت
  دارد) و بعد از ری‌استارت با `printenv` داخل کانتینر **اثبات** می‌کند؛ مغایرت
  ⇒ خروج با کد ۳ و دستورهای عیب‌یابی.
- **تشخیصِ قطعیِ مسیر:** پیش‌بررسیِ پروکسی حالا CONNECT واقعی به یک DC تلگرام
  می‌زند (نه فقط greeting)؛ اگر پروکسی نرسد و مستقیم برسد، خودکار مستقیم
  می‌رود؛ اگر هیچ‌کدام نرسند، پیامِ `[VoiceNet] no egress path to Telegram …
  restart the warp container` می‌دهد. ابزارِ `tools/net_check.py` وضعیتِ
  DC1…DC5 را هم مستقیم و هم از پروکسی نشان می‌دهد.
- **دامِ ری‌استارتِ warp:** ربات و warp یک netns مشترک دارند؛ ری‌استارت/ری‌کریتِ
  تنهای warp ربات را با `OSError: [Errno 101] Network is unreachable` می‌کشد.
  همیشه با هم: `up -d --force-recreate warp bot`
  (`tools/deploy_voice_fix.sh --restart-warp`).
- **علتِ «ربات بالا نمی‌آید»:** `routefix` هم در netns مشترکِ warp است و قانونِ
  مسیرِ زیرشبکهٔ داکر را می‌گذارد؛ با recreate تنهای warp آن قانون نیست و ربات با
  `OSError: [Errno 101] Network is unreachable` روی postgres می‌افتد. همیشه:
  `up -d --force-recreate warp routefix bot`. علاوه بر آن اتصالِ
  `instance_lock` حالا ۱۲ بار × ۵ ثانیه تکرار می‌شود تا یک netns تازه ربات را
  نکشد.
- **قفلِ تک‌نمونه‌ای و بک‌اندِ جامانده:** `InstanceAlreadyRunning` بعد از recreate
  از یک session با `state=idle` می‌آمد که پستگرس هنوز زنده می‌پنداشت. حالا خطِ
  CRITICAL هویتِ نگه‌دارنده را می‌گوید و `tools/instance_lock_doctor.py
  --release-stale` فقط همان بک‌اندِ idle را می‌بندد (بک‌اندِ active را هرگز).
- **خوددرمانیِ قفل:** نگه‌دارندهٔ `idle` که اتصالش **قبل از** شروعِ پروسهٔ فعلی
  بوده، همان بک‌اندِ جامانده است و یک‌بار بسته می‌شود
  (`INSTANCE_LOCK_AUTOCLEAR=false` برای خاموش‌کردن). نگه‌دارندهٔ `active` یا
  تازه‌تر از ما هرگز لمس نمی‌شود.
- **تست:** ۸۷۳ تست (۶ skip) — `tests/test_voice_proxy_failopen.py` (۱۸)،
  `tests/test_fix_env_proxy.py` (۱۰)، `tests/test_net_check_and_egress.py` (۱۱).

</div>

---

## ویس: پایانِ بیلدِ صفر + بریکرِ مسیر مدیا + پروبِ خودکار (۱۴۰۵/۰۸/۲۰)

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۸/۲۰ — بر مبنای لاگ زندهٔ سفارش‌های **۱۳۴۹** و **۱۳۵۲**
(چت `-1004473844619`، `live=0`، موج ۳۱۹/۱۵). `BOT_VERSION` عمداً روی `2.3.23`
مانده؛ تأییدِ استقرار با `🔖 running commit: <sha>` و خطوط `[MediaTransport]` /
`[MediaProbe]` انجام می‌شود. جزئیات کامل:
[`docs/voice-media-transport-1405-08-20.fa.md`](docs/voice-media-transport-1405-08-20.fa.md).

### ۱) شکستِ مدیا یک اکانت نیست — یک چت است

- **لاگ:** پنج اکانتِ متفاوت (۱۵۰، ۱۳۴، ۱۳۸، ۱۲۱، ۱۲۴) روی **یک** چت، پشتِ‌سرهم
  `[VoiceJoinDiag] ... event=join_transport_failed join_task=failed
  detail='TimeoutError: TimeoutError'`؛ `presence=unknown`؛ چت‌های دیگر سالم.
- **معنی:** `play()` واقعاً شکست خورده (نه «دیر موفق شده») و ntgcalls نتوانسته
  دست‌دادنِ **WebRTC/UDP** با سرورِ مدیای آن کال را کامل کند.
- **فیکس (`voice_call_manager`):** بریکرِ **per-chat و چنداکانتی**؛ فقط با
  تأییدِ `VOICE_MEDIA_BREAKER_MIN_ACCOUNTS` (پیش‌فرض ۳) اکانتِ **متفاوت** در
  `VOICE_MEDIA_BREAKER_WINDOW_SECONDS` باز می‌شود، مکثش در هر بازشدن دوبرابر
  می‌شود (۲۴۰→۴۸۰→۹۰۰) و با اولین join موفق صفر می‌شود. هر شکستِ اکانت‌محور
  (frozen / invalid link / auth) هرگز در این شمارش نمی‌آید.
- کول‌داونِ طولانی دیگر **داخل** تسکِ join خوابانده نمی‌شود
  (`VOICE_STRATEGY_INLINE_WAIT_MAX`) تا اسلاتِ موج و بودجهٔ اکانت هدر نرود؛
  مسیرِ recovery مانیتور هم بریکر را رعایت می‌کند.
- هر بازشدن یک خطِ `[MediaTransport]` با تعداد اکانت‌های متفاوت و چک‌لیست می‌دهد
  (به‌جای هزاران خطِ تکراری).

### ۲) بیلدِ «صفر-ورودی» ساعت‌ها نمی‌چرخد

- **باگ:** `VOICE_BUILD_MAX_STALL_ROUNDS` فقط راندهای «هیچ کاندیدایی» را می‌شمرد؛
  چون همیشه یک اکانت برای تلاش بود، سفارش ۱۳۴۹ تا **موج ۳۱۹** و ۱۳۵۲ تا موج ۱۵
  پیش رفت بدون یک ورود.
- **فیکس (`order_executor`):** نگهبانِ `VOICE_BUILD_MAX_ZERO_JOIN_WAVES` (پیش‌فرض
  ۸): اگر آن‌قدر موجِ پیاپی هیچ اکانتی وارد نکند و `live=0` بماند، بیلد با خطِ
  `ERROR` صریح تمام می‌شود؛ سفارش `failed` و پیش‌پرداختِ مصرف‌نشده **اتمیک**
  عودت می‌شود. اگر حتی یک اکانت داخل باشد، هرگز تریپ نمی‌کند.

### ۳) مکثِ تشدیدشوندهٔ موج‌ها

- **باگ:** مکثِ ثابتِ ۲۰ ثانیه‌ای بعد از هر موجِ «سمت تلگرام»، یک قطعیِ چندساعته
  را دقیقاً با همان نرخ تکرار می‌کرد.
- **فیکس (`join_brain`):** `20 → 40 → 80 → 160 → 300` (سقف
  `VOICE_SYSTEM_PAUSE_MAX_SECONDS`) با `streak` در لاگ؛ اولین اکانتِ واردشده
  مکث را آزاد و شمارنده را صفر می‌کند. پنجرهٔ موج همچنان باریک نمی‌شود.

### ۴) پروبِ خودکارِ مسیر مدیا + تله‌متریِ زامبی

- جدید: `services/media_diagnostics.py` و `tools/media_diag.py` — در لحظهٔ
  بازشدن بریکر (حداکثر هر ۵ دقیقه) یک خطِ `[MediaProbe]` می‌دهد:
  `udp_dns_ok` / `udp_replies` (سه رزولور)، `warp_mtu`، `zombies`،
  `ffmpeg_children` و یک جملهٔ قابل‌اقدام.
- `[HostResources]` حالا `zombies`، `child_processes` و `ffmpeg_children` هم
  دارد؛ بالای `VOICE_ZOMBIE_WARN_THRESHOLD` (پیش‌فرض ۱۰۰) یک‌بار در ساعت
  `[HostHealth]` هشدار می‌دهد. (بنر همان سرور: **۸۸۳** و در `ps` واقعی
  **۹۵۵** زامبی، همه زیر یک PPID.)
- جدید: `tools/join_probe.py` — تستِ A/B تک‌اکانتی/تک‌چتی: «مسیر مدیا خراب است
  یا خودِ کال؟» با چاپِ خطای واقعی و وضعیتِ `phone.GetFullChannel`، بدونِ ساختِ
  سفارش. برای مقایسه با/بدونِ WARP هم قابل اجراست.
- لاگِ `[VoicePatch] active: …` هنگام ساختِ مدیرِ ویس، تا «کدِ اجراشده» با یک
  `grep` تأیید شود (چون روی سرور پچ به‌صورت فایل در working tree اعمال می‌شود و
  `git rev-parse HEAD` نسخهٔ قدیمی را نشان می‌دهد).
- **جاروی زامبی در خودِ ربات (`VOICE_ZOMBIE_REAPER`, پیش‌فرض روشن):**
  ntgcalls فرزندِ `ffmpeg` را اجرا می‌کند و هیچ‌کس آن را `wait()` نمی‌کند؛ هر
  جاروی ۶۰ ثانیه‌ای فقط فرزندانِ مستقیمِ همین پروسه با نام
  `ffmpeg/ffprobe/sh` را با `waitpid(WNOHANG)` جمع می‌کند و
  `[HostHealth] reaped N zombie child process(es)` لاگ می‌دهد. زیرپروسس‌های
  asyncio (`pg_dump`/`pg_restore`) هرگز لمس نمی‌شوند.

### ۵) تست و استقرار

- تست‌های جدید: `tests/test_media_transport_breaker.py`،
  `tests/test_process_hygiene.py`، `tests/test_media_diagnostics.py` و ۴ تستِ
  تشدید/نگهبان در `tests/test_telegram_system_failures.py`.
  مجموع: **۸۰۶ تست، ۸۰۰ موفق، ۶ skip**.
- ⚠️ این پچ **جایگزینِ رفعِ زیرساخت نیست**: اگر UDP/WARP/MTU یا خودِ کال خراب
  باشد، هیچ تغییری در کد اکانت را وارد نمی‌کند — ولی دیگر اکانت‌ها/سفارش‌ها را
  بی‌پایان نمی‌سوزاند، پولِ مصرف‌نشده برمی‌گردد و لاگ دقیقاً می‌گوید کجا خراب است.

</div>


## اکانت‌ها دوباره وارد ویسکال میشوند — join دیرهنگام + قفل سشن (۱۴۰۵/۰۸/۰۴)

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۸/۰۴ — بر مبنای لاگ زندهٔ سفارشهای ۱۱۴۵/۱۱۵۱/۱۱۵۲ (`live=0/42`).
`BOT_VERSION` عمداً روی `2.3.23` مانده تا گارد استقرار/پیشپرواز نسخه دستنخورده
بماند؛ برای تأیید استقرار از خط `🔖 running commit: <sha>` در بوت و لاگهای
`[VoiceJoin]`/`[SessionClose]` استفاده کنید. جزئیات کامل:
[`docs/voice-join-incident-1405-08-04.fa.md`](docs/voice-join-incident-1405-08-04.fa.md).

### ۱) موفقیتِ دیرهنگام `play()` دیگر دور ریخته نمیشود (علت اصلی)

- **باگ:** `JOIN_MEDIA_CONFIRM_TIMEOUT` (۴۰s) فقط مهلت *انتظار* ماست؛
  `pytgcalls.play()` همچنان ادامه پیدا میکرد. کد قدیمی `join_task.result()` را
  فقط وقتی میخواند که تسک در ابتدای بلوک fallback هنوز **pending** بود؛
  بنابراین `play()`ـای که ۴۰٫۵ ثانیه بعد موفق میشد، به `Join verification
  failed (timeout)` تبدیل میگردید — در حالی که اکانت داخل کال بود. نتیجه:
  `live=0/N`، `JoinGroupCall` دوم روی همان کلید، classifying اشتباه `NETWORK`،
  cooldown چت و سقوط پنجرهٔ موج به ۱.
- **فیکس:** `_join_task_verdict()` نتیجهٔ تسک مدیا را در **هر نقطه** (بعد از
  grace و تکتکِ پنجرهٔ انتشار) میخواند؛ `confirmed` ⇒ ثبت قطعی `JOINED`،
  `failed/cancelled` ⇒ پیام خطای واقعی به لایهٔ retry، `pending` ⇒ همان تسک در
  `_inflight_joins` میماند تا join دوبارهای صادر نشود. خطای عمومی بالا حذف شد و
  هر شکست یک خط `[VoiceJoinDiag]` با علت و وضعیت حضور دارد.
- `wall_timeout` در `_join_with_retries` اکنون مجموع پنجرههاست (نه ۶۰ ثانیهٔ
  ثابت) تا wrapper وسط خواندن نتیجهٔ دیرهنگام کوروتین را کنسل نکند.

### ۲) تایماوت ۵ ثانیهای teardown دیگر کلید سشن را تا ابد قفل نمیکند

- **باگ:** `_disconnect_voice_app` با مهلت ۵s (کوتاهتر از `TCP.TIMEOUT=10`ِ
  kurigram) `Client.stop()` را نیمهکاره کنسل میکرد؛ `session` زنده میماند،
  اکانت محلی قرنطینه میشد و جاروی heal همان شکست را هر ۵۴۰s تکرار میکرد
  (`Pyrogram disconnect unconfirmed: TimeoutError` برای شش اکانت در یک ثانیه).
- **فیکس:** مهلت قابلتنظیم `VOICE_SESSION_CLOSE_TIMEOUT` (پیشفرض ۲۰s)، **یک**
  تسک teardown بهازای هر کلاینت که بعد از تایماوت هم در پسزمینه ادامه مییابد،
  مسیر پلکانی `terminate → disconnect → session/TCP` و آزادکردن کلید فقط بعد
  از اثبات بستهشدن سوکت. جاروی heal تسک درجریان را هر ۳۰s (نه ۵۴۰s) پروب
  میکند. `voice_updates.resume()` هم از بیصدا ماندن دائمی آپدیتها بعد از یک
  teardown ناموفق جلوگیری میکند.

### متفرقه

- ۱۳ تست آفلاین تازه (`tests/test_join_late_media_confirm.py`،
  `tests/test_session_close_resume.py`) شامل بازتولید دقیق لاگ حادثه.
- کل سوئیت آفلاین: **۷۶۰ تست، ۷۵۴ موفق، ۶ skip**.
- پچ آمادهٔ اعمال روی همان درخت پروداکشن: `hotfix/voice-join-2026-10-26.diff`.
- یادآوری زیرساختی: بنر همان سرور `956 zombie processes` و
  `*** System restart required ***` دارد؛ در پنجرهٔ بدون سفارش، وضعیت تونل
  WARP و زامبیها را بررسی/ریبوت کنید. کندی واقعی `play()` همچنان ممکن است —
  منتها اکنون لاگ میشود و join موفق دیگر دور ریخته نمیشود.

</div>

---

## طوفانِ ۵۰۰ تلگرام دیگر آپدیت‌های ویس‌کال را بی‌صدا دور نمی‌ریزد (۲.۳.۲۳)

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۱۴ — بر مبنای لاگ زندهٔ سفارش ۹۹۴ روی همان درخت پروداکشن (`184314a`). `BOT_VERSION` عمداً روی `2.3.23` مانده (گارد استقرار/پیش‌پرواز نسخه دست‌نخورده)؛ برای تأیید استقرار از خط `🔖 running commit: <sha>` در بوت استفاده کنید.

- **ریشهٔ خطا کجاست:** کلاینت ویس باید `no_updates=False` باشد، چون PyTgCalls رویدادهای ویس‌کال (`UpdateGroupCall*`، شرکت‌کننده‌ها، LEFT_CALL/CALL_ENDED) را از همان dispatcher پایروگرام می‌گیرد. با آپدیتِ روشن، خودِ کتابخانه در `Client.handle_updates` برای حل‌کردنِ min-peerها متد `updates.GetChannelDifference` را صدا می‌زند. تلگرام در گروه/کانال شلوغ به این فراخوانی `500 PERSISTENT_TIMESTAMP_OUTDATED` می‌دهد («treat this like an RPC_CALL_FAIL»).
- **باگ ۱ — طوفانِ لاگ:** `Session.invoke` هر ۵۰۰ را قابل‌تکرار می‌داند؛ پس `MAX_RETRIES=10` بار با تأخیر `RETRY_DELAY=1s` تلاش می‌کند و هر بار یک خط `[N] Retrying "updates.GetChannelDifference" due to: ...` می‌نویسد. در لاگ سفارش ۹۹۴ این یعنی صدها خط WARNING در ثانیه برای هر اکانت؛ نوشتن لاگ همگام است، پس همان ثانیه‌ها مستقیماً از event loopِ join/ویس کم می‌شد و `docker logs` عملاً غیرقابل خواندن بود.
- **باگ ۲ (اصلی) — دور ریخته‌شدنِ بی‌صدای آپدیت‌ها:** بعد از ۱۰ تلاش، `Session.invoke` خطای واقعی را دور می‌اندازد و یک `TimeoutError` خالی می‌سازد. `handle_updates` فقط `ChannelPrivate` و `PersistentTimestampOutdated/Invalid` را می‌گیرد، پس این `TimeoutError` از کوروتین بیرون می‌زند و آن را **وسط حلقهٔ `for update in updates.updates` می‌کُشد**؛ یعنی هر آپدیتی که در همان بسته بعد از آن پیام می‌آمد — از جمله رویدادهای ویس‌کال که PyTgCalls و مانیتور حضور به آن‌ها وابسته‌اند — بدون هیچ ردی دور ریخته می‌شد (exception تسک هم هرگز retrieve نمی‌شود). نتیجهٔ عملی: آمار `live` کهنه، از دست رفتن LEFT_CALL/CALL_ENDED، و «حاضر» ماندنِ اکانتی که قبلاً افتاده است.
- **فیکس (`services/pyrogram_updates_guard.py`):** همان فراخوانیِ اختیاری (best-effort) حالا سریع‌شکست است: حداکثر `PYROGRAM_UPDATES_DIFF_ATTEMPTS` تلاش (پیش‌فرض ۲) بدون تأخیر ۱ ثانیه‌ای، ۵۰۰ اصلاً در حلقهٔ تنگ تکرار نمی‌شود، و خطایی به `handle_updates` می‌رسد که **خودِ کتابخانه از قبل نادیده می‌گیرد** ⇒ بقیهٔ بستهٔ آپدیت مثل قبل dispatch می‌شود. `FloodWait` همان سیاست قبلی را دارد (زیر آستانه می‌خوابد و دوباره می‌فرستد) و بقیهٔ خطاهای RPC (۴۰۰/۴۰۳/۴۰۶/۴۲۹) دست‌نخورده به فراخوان برمی‌گردند. سیاست retry هیچ فراخوانیِ دیگری عوض نشده است.
- **تور ایمنی + دیدپذیری:** اگر هر خطای دیگری هم بستهٔ آپدیت را بکُشد، از این پس به‌جای سکوت، یک خط ERROR صریح با نوع خطا و شمارندهٔ `packets_lost` نوشته می‌شود (`[UpdatesGuard] update packet lost (...)`). خلاصهٔ دوره‌ای `[UpdatesGuard]` هم تعداد fast-fail و بسته‌های نجات‌یافته را گزارش می‌دهد.
- **لایهٔ دومِ لاگ:** فیلتر `RepeatWarningFilter` هشدارهای یک‌شکلِ پیاپیِ `pyrogram.*` را در هر بازهٔ `PYROGRAM_LOG_DEDUPE_WINDOW` (پیش‌فرض ۳۰s) به یک خط خلاصه می‌کند؛ خط اول همیشه رد می‌شود و خط بعدی تعداد خط‌های جمع‌شده را می‌گوید، پس هیچ سیگنالی گم نمی‌شود (طوفانِ پیش‌بینی‌نشدهٔ بعدی هم کنسول را نمی‌بلعد).
- **fail-open و کلید خاموش:** وصله قبل از نصب، امضای `Session.invoke`/`Session.send` و قابل‌ساختن بودن `PersistentTimestampOutdated` را در نسخهٔ نصب‌شده بررسی می‌کند؛ اگر ساختار کتابخانه عوض شده باشد، **هیچ چیز وصله نمی‌شود** و رفتار کتابخانه دست‌نخورده می‌ماند (با یک WARNING). `install_updates_guard()` هم idempotent است و هم از `main.py` و هم از `services/voice_call_manager.py` صدا زده می‌شود تا مسیرهای بدون `main.py` (tools/، اسکریپت‌های تشخیصی) هم پوشش داده شوند. کلید خاموش: `PYROGRAM_UPDATES_GUARD=false`.
- **لغوِ سفارش دوباره از مسیرِ رسمیِ توقف رد می‌شود، بدونِ معطل‌کردنِ دکمه:** آخرین کامیتِ استقرار (`184314a` — «respond before Telegram cleanup») برای فرار از همان بلوکه‌شدنِ ۱۰ ثانیه‌ایِ `GetChannelDifference`، به‌جای `stop_active_order` یک `task.cancel()` + `_cleanup_order`ِ دستی گذاشته بود. حالا که ریشه رفع شده، کلِ مسیرِ رسمیِ توقف (grace برای worker، `_cleanup_order`ِ pace‌شده، نوشتن وضعیت `stopped`، `suppress_cancel_log`) در یک تسکِ پس‌زمینهٔ **رهگیری‌شده** (strong ref، مثل بقیهٔ تسک‌های executor) اجرا می‌شود و callback همان‌طور فوراً پاسخ می‌گیرد. سه رجرسیونِ آن نسخهٔ دستی هم رفت: گزارش تکراری/ناقص «cancelled» (چون `suppress_cancel_log` هرگز ست نمی‌شد)، رقابتِ workerِ لغوشده با پاک‌سازی (بدونِ grace)، و **لغوِ بعد از ری‌استارت**: وقتی سفارش در `active_orders` نبود (سفارشِ بازیابی‌شده) هیچ اکانتی از ویس خارج نمی‌شد — پول برگشت می‌خورد و اکانت‌ها داخل کال می‌ماندند؛ دقیقاً همان شاخه‌ای که `stop_active_order` در آن به `vcm.stop_all_for_order` می‌افتد.
- **تست:** `tests/test_updates_guard.py` (۲۳ تست آفلاین با stub پایروگرام) + `tests/test_updates_guard_kurigram.py` (۵ تست روی wheelِ پین‌شدهٔ `kurigram==2.2.26`، با skip وقتی پایروگرام نصب نیست): واقعی‌بودنِ نوع خطا به‌جای `TimeoutError`، سقف تلاش‌ها، نبودِ خواب ۱ ثانیه‌ای، حفظِ بستهٔ آپدیت در خطای ترابری، دست‌نخورده ماندنِ سیاستِ retry برای بقیهٔ RPCها (مثل `phone.JoinGroupCall`)، تور ایمنیِ `handle_updates`، رفتار فیلتر لاگ، fail-open بودنِ گارد و سبز شدنِ دوبارهٔ `test_duplicate_cancel_callback_never_credits_wallet_twice` (که از `184314a` قرمز مانده بود) + ۲ تست تازه برای لغوِ بدونِ worker. **کل سوئیت: ۷۱۳ تست، همه موفق، ۶ skip** (`TZ=Asia/Tehran`). خروجی اندازه‌گیری‌شدهٔ سناریوی سه کلاینتِ هم‌زمان با ۵۰۰ تلگرام: **قبل** ۳۰ خط لاگ و `0/6` آپدیتِ dispatch‌شده؛ **بعد** ۱ خط لاگ و `6/6` آپدیت. این‌ها آزمون آفلاین‌اند؛ رفتار زندهٔ تلگرام را اثبات نمی‌کنند.

</div>

---

## قفل محلی اکانت‌ها خودترمیم شد؛ بیلد صفر اکانت تحویل نمی‌شود (۲.۳.۲۳)

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۱۱ — مشکل گزارش‌شده: «سفارش داشتیم اصلاً وارد ویس‌کال نشدن و نتونستند کار کنند». طوفان تایم‌اوتِ تلگرام (۰۰:۲۶ به بعد) باعث شد هر اتصالِ نیمه‌باز، اکانت را **عمراً** در quarantine محلی پروسه قفل کند: `[VoiceMemory] quarantined: 22` از ۴۲ اکانت، موج‌های فیل‌شده در ۰-۲ ثانیه، و بیلدِ سفارش ۹۴۱ با `live=0/22`.

- **جاروی خودترمیم (`heal_quarantine_holds`).** همان حلقهٔ نگهدار، قفل‌های محلی را دوباره بررسی می‌کند: teardown مجدد، و فقط با **تأییدِ** قطع‌شدن، قفل برداشته می‌شود. اکانتی که سفارش زنده‌ای لازم دارد هرگز دست‌نخورده می‌ماند؛ probe ناموفق backoff می‌کند تا DCِ خراب کوبیده نشود.
- **تفکیک دلیل.** `SESSION_IN_USE[uncertain]` (قفل محلیِ قابل‌بازگشت) حالا فقط defer می‌شود با حفظِ بودجهٔ تلاش؛ دیگر slot را برای سفارش terminal نمی‌کند. دلایل ماندگار (رجیسترِ دیتابیسی `AUTH_KEY_DUPLICATED`، سشن جابه‌جا/کهنه) مثل قبل‌اند.
- **زمان‌بندی آگاه.** انتخاب کاندیدا و دورِ second-chance، اکانتِ قفل‌شده را تا بازشدن قفل برنمی‌دارند؛ به‌جای موج فیل‌های صُفرثانیه‌ای، یک پنجرهٔ heal صبر می‌کنند. `FAILED → STARTING` هم ترنزیشن مجاز شد (نویز «invalid transition» در second-chance حذف شد).
- **ممنوعیت تحویل صفر.** بیلدی که هنوز هیچ اکانت زنده ندارد برای آزادشدن استخر تا `VOICE_STARVED_WAIT_ROUNDS_ZERO_LIVE` راند (پیش‌فرض ۴۵×۲۰ ثانیه) صبر می‌کند؛ زمان پولی بعد از بیلد شروع می‌شود، پس این صبر رایگان است.
- **تست:** ۲۲ تست تازه در `tests/test_quarantine_heal.py`. کل سوئیت: **۶۸۳ تست، ۶۷۷ موفق، ۶ skip** (با `TZ=Asia/Tehran`).

</div>

## گزارش پایان سفارش فقط یک‌بار در کانال (۲.۳.۲۳)

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۱۰ — مشکل گزارش‌شده: «دوبار گزارش سفارشات رو در کانال می‌فرسته». دو علت مستقل پیدا و بسته شد:

- **مسابقهٔ جابِ انقضا با خودِ اجراکننده (علت اصلی).** جابِ `check_expired_orders_job` هر ۶۰ ثانیه سفارش‌های سرِرسیده را می‌پاید، ولی `_finish_order` قبل از اینکه وضعیت را `completed` کند، **خروجِ پله‌ای ده‌ها اکانت** از کال و گروه را انجام می‌دهد (برای ۴۰ اکانت به‌راحتی بیشتر از یک‌دقیقه). در این فاصله سفارش در DB هنوز `running` است، پس جاب آن را «منقضی» می‌دید، **تسکِ در حال پایان را کنسل می‌کرد**، خودش `complete_order` می‌زد و گزارش دوم را می‌فرستاد (و در مسیر `stop_active_order` بدون سرکوب، یک گزارش «لغو» هم اضافه می‌شد). حالا: تا وقتی سشنِ خودِ اجراکننده روی سفارش زنده است و از مهلت کمتر از ۵ دقیقه گذشته، جاب دخالت نمی‌کند (`expiry_owned_by_live_session`)، و در حالت واقعاً گیرکرده هم `suppress_cancel_log=True` می‌دهد تا فقط یک گزارش پایانی برود.
- **قفلِ یک‌بارمصرفِ گزارش‌های پایانی.** در `_log_to_channel` برای انواع `completed`/`cancelled`/`failed` یک claim اتمیک (بدون `await` بین بررسی و ثبت) اضافه شد: هر سفارش در هر ربات فقط **یک** گزارش پایانی می‌گیرد و تلاش دوم با پیام `duplicate 'completed' report suppressed` در لاگ سرکوب می‌شود. اگر ارسال شکست بخورد، claim آزاد می‌شود تا تلاش بعدی بتواند بفرستد (گزارش گم نمی‌شود). گزارش‌های `started`/`scheduled` مثل قبل تکرارشدنی‌اند.
- **دوباره‌فرستادن روی خطای ارسال.** `_log_to_channel` قبلاً روی **هر** خطای ارسال Markdown یک نسخهٔ متن‌ساده هم می‌فرستاد؛ یک تایم‌اوت/فیلتر/قطعی شبکه که پیام را رسانده بود، گزارش تکراری می‌ساخت. حالا fallback فقط برای خطای **فرمت** (`BadRequest` مربوط به entity/parse) انجام می‌شود.
- **تست:** ۱۴ تست تازه در `tests/test_report_dedupe.py` (یک‌بار‌بودن completed/cancelled/failed، مستقل‌بودن انواع، تکرارشدنی‌بودن started/scheduled، تفکیک per-bot، آزادسازی claim بعد از شکست، fallback فقط برای خطای فرمت، و رفتار جابِ انقضا در سه حالت: سشنِ در حال پایان، سفارش بی‌سشن، سشنِ گیرکرده). کل سوئیت: **۶۶۱ تست، ۶۵۵ موفق، ۶ skip**.

</div>

---

## سؤال از مشتری وقتی ویس‌چت بسته شد + عودت زمانِ سرویس‌نشده (۲.۳.۲۳)

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۱۰ — روی همان درخت پروداکشن (`c8259a5` + `v2323-full-port.diff`). `BOT_VERSION` عمداً دست‌نخورده مانده؛ برای تأیید استقرار همان خط `🔖 running commit: <sha>` معتبر است.

- **وقتی کالِ گروه از سمت تلگرام بسته می‌شود، از خودِ مشتری می‌پرسیم.** تا پیش از این، ویس‌چتِ بسته فقط «علامت» می‌خورد و تایمر و بیلینگ ادامه داشت (تصمیم قبلی). حالا لحظهٔ بسته‌شدن (`chat_closed_since`) ثبت می‌شود و یک‌بار برای **مالک سفارش** پیامی با دو دکمه می‌رود: «✅ ادامه می‌دهم» / «⛔️ نه، تسویه کن»، به‌همراه یک خطِ فالبک با دکمهٔ ریپلای و ذکر کلمهٔ «پایان». سؤال در هر بسته‌شدن فقط **یک‌بار** پرسیده می‌شود (`_chat_closed_ask_gate`) و با باز شدن کال تازه دوباره مسلح می‌شود.
- **تا وقتی مشتری جواب نداده، بیلینگ ادامه دارد.** این عمدی و ضدسوءاستفاده است: با بستن کال نمی‌شود زمان مصرفی را مجانی گرفت. اگر مشتری هیچ جوابی ندهد، هیچ اتفاق خودکاری نمی‌افتد و سفارش مثل قبل تا پایان مهلت ادامه می‌یابد.
- **«نه، تسویه کن» → فقط زمانِ استفاده‌شده تا لحظهٔ بسته‌شدن کال حساب می‌شود** و باقی مبلغ به **کیف پول** برمی‌گردد (`Transaction(type='order_refund')`)؛ نه عودت درگاه. برای این کار `compute_prorated_settlement`/`compute_order_settlement` پارامتر `bill_until` گرفتند (سقفِ بیلینگ؛ هرگز بیشتر از `now`) و `settle_and_refund_order` همان را به `settle_cancel_order` می‌دهد؛ یعنی همان مسیر اتمیکِ قفل‌دارِ لغو. فشردن دوبارهٔ دکمه یا دکمهٔ کهنه فقط پیام «قبلاً لغو شده» می‌گیرد و هیچ عودت دوباره‌ای انجام نمی‌شود (تست idempotency).
- **«ادامه می‌دهم» یعنی انتظار محدود، نه انتظار بی‌پایان.** مارکر بسته‌بودن پاک می‌شود تا اگر در همان گروه «ویس‌چت تازه» شروع شد اکانت‌ها خودشان برگردند؛ ولی اگر کال تا `VOICE_CHAT_CLOSED_CONTINUE_GRACE_SECONDS` (پیش‌فرض ۶۰۰ ثانیه) تازه نشود، سفارش **خودکار** با `canceled_by_role='سیستم (کال باز نشد)'` تسویه می‌شود و مبلغ زمانِ سرویس‌نشده برمی‌گردد. اگر تسویه دستی زودتر انجام شده باشد، پیام تکراری/عودت تکراری ندارد.
- **پیام‌ها به هویت مقیدند.** تسویه با `expected_user_id` (آی‌دی داخلی مالک سفارش) و `bot_id` انجام می‌شود؛ مشتری/ربات دیگر نمی‌تواند سفارش دیگری را تسویه کند. فالبک متنی «پایان» هم فقط سفارش‌های «همین کاربر» با `chat_closed` را می‌بندد و اگر چنین سفارشی نباشد، دست به هیچ پیامی نمی‌زند.
- **گاردِ cutoff:** اگر مقدار `bill_until` یک epoch معتبر نباشد (مثلاً مقدار monotonic یا timestampِ naiveِ یک سرور غیر-UTC)، بی‌سروصدا کل سفارش عودت **نمی‌شود**؛ با یک هشدار نادیده گرفته می‌شود و بیلینگ تا `now` ادامه می‌یابد. تست‌های بخش مالی هم مستقل از TZ شده‌اند (`calendar.timegm`) چون همین اختلاف ۳.۵ ساعته در سرور با `TZ=Asia/Tehran` چهار تست را قرمز کرده بود.
- **هیچ رشتهٔ تازه‌ای در مسیر پرداخت/تماس عوض نشده و `BOT_VERSION` دست‌نخورده است.** کدهای `VOICE_CHAT_CLOSED_CONTINUE_GRACE_SECONDS` در `config.py`/`.env.example` قابل تنظیم است (۰ = خاموش‌کردن تسویهٔ خودکار پس از پاسخ «ادامه»).
- **تست:** ۳۱ تست تازه در `tests/test_chat_closed_ask_flow.py` (سقف بیلینگ/`bill_until`، گیتِ یک‌بار‌پرسیدن، انتخاب cutoff از VCM و fallback، پاس‌شدن محاسبه‌گر به لایهٔ DB، متن سؤال و دکمه‌ها، هندلر keep/stop، مالک غیرمجاز، دکمهٔ کهنه، تسویهٔ خودکار پس از مهلت، فالبک متنی «پایان»). کل سوئیت: **۶۴۷ تست، ۶۴۱ موفق، ۶ skip** (هم با TZ=UTC و هم با TZ=Asia/Tehran سرور).

</div>

---

## بستهٔ اصلاحی روی ۲.۳.۲۳ — خطاهای سمت تلگرام، اسلات‌های سوخته، گزارش کسری، طوفان ghost

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۹ — بر مبنای لاگ سفارش‌های ۹۳۰ و ۹۳۱ روی همان درخت پروداکشن (`c8259a5` + `v2323-full-port.diff`). `BOT_VERSION` عمداً روی `2.3.23` مانده تا گارد استقرار/پیش‌پرواز نسخه دست‌نخورده کار کند؛ برای تأیید استقرار از خط `🔖 running commit: <sha>` در بوت استفاده کنید.

- **خطای سمت تلگرام دیگر اکانت را نمی‌سوزاند.** `[500 INTERDC_X_CALL_ERROR]`، خطای داخلی ۵۰۰، تایم‌اوت ترابری و «join بدون پاسخ» مقصر اکانت نیستند؛ در `join_brain` باکت تازهٔ `OUTCOME_SYSTEM` اضافه شد و اجراکننده این اکانت را بن نمی‌کند، بودجهٔ تلاشش را خرج نمی‌کند و بعد از مکث کوتاه (`VOICE_SYSTEM_FAILURE_PAUSE_SECONDS`) همان اکانت را دوباره امتحان می‌کند. پیش‌تر این خطا در مسیر عمومی می‌افتاد و پیام «gave up … replaced from pool» می‌داد؛ یعنی یک قطعی تلگرام کل استخر را می‌سوزاند.
- **موجِ خطای زیرساختی پنجرهٔ Join Brain را باریک نمی‌کند.** یک موج که فقط به‌خاطر خطای سمت تلگرام شکست خورده، فقط موج‌های بعدی را مکث می‌کند (`VOICE_SYSTEM_PAUSE_SECONDS`)؛ خطاهای اکانت‌محور (frozen/dead/406/SESSION_IN_USE) هم از نرخ خطای موج کنار گذاشته شدند تا دو اکانت فریز‌شده کل ساخت ۴۲ اکانتی را سریالی (window=1) نکنند. حسابداری هر موج شامل `wave_system`/`wave_account_specific` و شمارندهٔ `system_fails` در Brain است.
- **تایم‌اوت بالاآمدن انجین دیگر اکانت را برای همیشه قرنطینه نمی‌کند.** `_start_engine_with_retries` همان هندل `PyTgCalls` را تا `VOICE_ENGINE_START_ATTEMPTS` بار (پیش‌فرض ۳) با `VOICE_ENGINE_START_TIMEOUT` دوباره `start()` می‌کند؛ انجین دوم روی همان کلید ساخته نمی‌شود. پیام `client init error: ` (خالی، از `TimeoutError` بی‌متن) هم دیگر خالی نیست و نوع/دلیل خطا را می‌برد. در سفارش ۹۳۰ همین یک تایم‌اوت ۱۵ ثانیه‌ای اکانت‌های ۱۵۶ و ۱۴۲ را سوزاند و بیلد روی ۳۸/۴۲ تمام شد.
- **«بی‌پیشرفت» در فاز ساخت سقف دارد و کسری همیشه گزارش می‌شود.** حلقهٔ ساخت هر دور انتظارِ بدون رشد live را می‌شمارد (`VOICE_BUILD_MAX_STALL_ROUNDS`) و هنگام پایان زیر هدف، یک هشدار صریح با تفکیک دلیل جاهای خالی می‌دهد: `terminal/unusable`، `out-of-budget`، `retryable-left`، `held-by-other-orders` (هم در لاگ، هم در `active_orders[order]["build_shortfall"]`). اکانت‌های `_voice_terminal` هم دیگر نه انتخاب می‌شوند و نه بیلد را بیدار نگه می‌دارند.
- **«غایب» اسنپ‌شات اشتراکی، تنها مدرک قطع‌شدن نیست.** اسنپ‌شات اشتراکی هر چت در هر سیکل یک پیمایش صفحه‌بندی‌شده است و در ویس‌کال‌های بزرگ می‌تواند ناقص باشد؛ در سفارش ۹۳۰ هشت اکانت پشت‌سرهم `media_transport_lost → confirmed_disconnect → recovered` می‌شدند و هر بار ری‌جوین تازه می‌زدند. اکنون قبل از اینکه «غایب» به شمارش قطع‌شدن (و ری‌جوین) برسد، یک بررسی مستقیمِ همان اکانت (`_is_in_voice_call(force_direct=True)`) انجام می‌شود: `True` ⇒ اسنپ‌شات ناقص بوده و اسلات می‌ماند، `None` ⇒ ناشناخته و شمارش نمی‌شود، `False` ⇒ قطع واقعی و مسیر بازگشت مثل قبل. با `VOICE_PRESENCE_DIRECT_RECHECK=false` می‌توان خاموشش کرد.
- **آپدیتهای موتور برای چتهایی که سفارش در آنها نیست، دیگر به سفارش نسبت داده نمیشوند.** در لاگ سفارش ۹۳۲، آپدیتهای کهنهٔ چتِ سفارش ۹۳۰ (همان اکانتها، سفارش قبلی) با `order=932` لاگ میشد و ردیف drop جعلی مینوشت و حتی listener چت بیربط را خاموش میکرد. اکنون فقط binding فعالِ همان (اکانت، چت) میتواند رکورد سفارش بسازد؛ بقیه با `stale_chat_update` ثبت میشوند و به دفتر drop راه پیدا نمیکنند.
- **«ویس‌چت از سمت مقابل بسته شد» تشخیص داده میشود و چرخهٔ بیهوده قطع میشود.** در سفارش ۹۳۲، مشتری ۵۰ ثانیه بعد از شروع بیلینگ کال را بست؛ همهٔ اکانتها `CLOSED_VOICE_CHAT` دادند ولی ربات همچنان `live=40/42` میشمرد و بازسازی مدیا را تکرار میکرد که فقط `ntgcalls: Call ... not found, already removed` تولید میکرد. اکنون چت با تأیید چند اکانتِ همان سفارش (`VOICE_CHAT_CLOSED_MIN_ACCOUNTS` در بازهٔ `VOICE_CHAT_CLOSED_WINDOW_SECONDS`) «بسته» علامت میخورد، تا `VOICE_CHAT_CLOSED_GRACE_SECONDS` هیچ ری‌جوین/بازسازی مدیایی انجام نمیشود، یک join موفق فوراً پاکش میکند (کال تازه در همان گروه سرو میشود)، و اجراکننده وضعیت را صریح نشان میدهد: `chat=CLOSED` در شمارش ثانیهها + یک هشدار خط + `active_orders[order]["chat_closed"]`.
- **تست:** ۱۰ تست تازه در `tests/test_voice_chat_closed.py` (نسبتدهی درست، تأیید حداقلی، توقف بازسازی مدیا، انقضا، پاک‌شدن با join موفق، سیم‌کشی اجراکننده). کل سوئیت: **۶۱۶ تست، ۶۱۰ موفق، ۶ skip** (۱۰ تست تازه از آخرین استقرار). این‌ها آزمون آفلاین‌اند: رفتار زندهٔ تلگرام (InterDC، لیست شرکت‌کنندگان، باز/بسته شدن کال) را اثبات نمی‌کنند.

</div>

---

## نسخهٔ ۲.۳.۲۳ — صرف‌نظر آگاهانه از دقیقاً ۲۲ سشن inactive نامعلوم

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۲ — مالک استقرار ۲.۳.۲۲ و شمار `inactive: 22`، نشانگر ۴۰۶: `0` و قفل حادثهٔ فعال را گزارش کرد. سپس صریحاً گزینهٔ حذف **تمام ۲۲ ردیف باقی‌مانده** را حتی با احتمال سالم‌بودن بعضی سشن‌ها، **بدون اتصال/OTP** انتخاب کرد. حذف تا زمان استقرار این نسخه و تأیید تازهٔ سوپرادمین در سرور انجام نشده است.

- دکمهٔ جدید منوی شیشه‌ای سوپرادمین «🗑 حذف آگاهانهٔ همهٔ ۲۲ inactive نامعلوم (بدون پروب)» فقط وقتی برای ربات اصلی (`bot_id=1`) نمایش داده می‌شود که قفل ماندگار فعال، نشانگر قرنطینهٔ تازه صفر و شمار دقیق نامزدهای unknown inactive **۲۲** باشد. این مسیر از حذف موارد اثبات‌شده و نشانگرهای ۴۰۶ جداست؛ **هیچ‌یک از این ۲۲ سشن پروب نمی‌شود**. پیش‌نمایش همهٔ IDها و هشِ تمام ستون‌های ردیف، سپس تأیید یک‌بارمصرف مقید به سوپرادمین/ربات/چت با مهلت ۵ دقیقه لازم است. اگر یک ID، شمار یا هر ستون/کلید عوض شود، کل حذف لغو می‌شود؛ گزینهٔ «حذف همه» عمومی یا اجرای پس‌زمینه وجود ندارد.
- تراکنش DB مجدداً تعمیرات سراسری، قفل پایدار حادثه، نبود نشانگر تازه، نبود سفارش `running/pending/scheduled≤۳۰دقیقه` و نبود پرداخت pending تازه/بی‌زمان در **همهٔ ربات‌ها** را کنترل می‌کند. در PostgreSQL قفل کوتاه تراکنشیِ سفارش/پرداخت/اکانت/خروج‌تأخیری، تغییرات هم‌زمان و ردیف‌های تازه را تا commit مسدود می‌کند. حذف ۲۲ ردیف و لغو خروج‌های تأخیری مرتبط یکجا انجام می‌شود؛ اکانت‌های active، نمایندگی‌ها، سوابق سفارش/تماس/مالی و **قفل حادثه** باقی می‌مانند. بکاپ خصوصی معتبر توسط گارد استقرار قبل از تغییر سرویس گرفته می‌شود.
- **این تصمیم حذف ردیف و کلید ذخیره‌شده از DB/لیست است؛ نه تشخیص خرابی/دلیت‌اکانت تلگرام، نه ابطال حساب در تلگرام و نه حل منشأ ۴۰۶.** پس از استقرار نیز صحت تماس واقعی/تسویه و علت اصلی حادثه نیازمند بررسی مستقل است. تست‌های آفلاین تراکنش، rollback، انقضا و مسیر منو را پوشش می‌دهند ولی وضعیت زنده را ثابت نمی‌کنند.

</div>

---

## نسخهٔ ۲.۳.۲۲ — حذف آگاهانهٔ کلیدهای ۴۰۶ بدون اتصال، با قفل حادثهٔ ماندگار

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۲ — در زمان تهیهٔ این نسخه، کاربر اجرای ۲.۳.۲۱ و سه نشانگر ۴۰۶ برای ردیف‌های `13`، `16` و `17` گزارش کرده بود. **بعداً استقرار ۲.۳.۲۲ و صفرشدن شمار نشانگرها را گزارش کرد**؛ از این محیط هیچ اجرای مستقیم روی سرور یا تأیید دیتابیس زنده انجام نشده است.

- تصحیح مهم: **اگر سوپرادمین نمی‌خواهد این سه حساب را با OTP/2FA نگه دارد، برای حذف ردیف‌ها نیازی به اتصال به سشن‌های باطل یا ورود دوباره نیست.** منوی شیشه‌ای «☠️ حذف اکانت‌های دلیت‌شده» اکنون مسیر جداگانهٔ **«🗑 حذف سشن‌های ۴۰۶ِ قرنطینه‌شده»** با شمار، پیش‌نمایش شناسه‌های دقیق، گزینهٔ تک‌ردیفی و تأیید نهایی پنج‌دقیقه‌ای دارد. این عملیات *انتخاب آگاهانهٔ مالک برای حذف کلید/ردیف ذخیره‌شده* است، نه ادعای حذف خود حساب تلگرام یا اثبات سلامت ۲۲ کلیدِ نامعلوم. منوی حذف مواردِ واقعاً تأییدشدهٔ `USER_DEACTIVATED`/۴۰۱ همچنان مجزا و دست‌نخورده است.
- حذف بدون MTProto و تنها برای ردیف `inactive` همان ربات با نشانگر دقیق `CLEANUP_REVIEW_406_HOLD` و `cooldown` انجام می‌شود؛ نقش سوپرادمین، شناسهٔ کاربر/چت/ربات، nonce مصرف‌شونده، زمان انقضا، شناسه‌ها و fingerprint کلیدِ همان پیش‌نمایش، تعمیرات سراسری، نبود سفارش فعال/درصف/سررسید نزدیک **در همهٔ ربات‌ها** و تراکنش DB کنترل می‌شوند. با تغییر هر ردیف یا افزوده‌شدن نامزد جدید، حذف گروهی تماماً لغو می‌شود. خروج‌های تأخیریِ همان ردیف‌های حذف‌شده لغو، اما سوابق سفارش/تماس/مالی حفظ می‌شود. بکاپ خصوصیِ معتبر پیش از تأیید لازم است؛ گارد استقرار قبل از تغییر سرویس از DB بکاپ می‌گیرد.
- **حذف آخرین نشانگر نباید ناخواسته قفل بررسی را باز کند:** یک گاردِ پایدار برای همان `bot_id` در `bot_settings` همراه با حذف یا ثبت ۴۰۶، در همان تراکنش فعال می‌شود. بررسی گروهی، تأیید قدیمی، پروب تک‌اکانتی کلیدهای دیگر و job اسپم زمان‌بندی‌شده حتی پس از حذف یا ورود تازهٔ سه ردیف، تا تعیین علت حادثه متوقف می‌مانند. ردیف‌های ۲۲ نامزد باقی‌مانده پروب یا حذف نمی‌شوند؛ رفع این قفل خودکار نیست و ریشهٔ تداخل را نیز اثبات نمی‌کند.
- **۴۲۱ تست آفلاین: ۴۲۰ موفق، ۱ skip**؛ SQL/تراکنش، منو، nonce، نقش سوپرادمین، حذف دقیق سه ردیف و بقای قفل پس از حذف پوشش داده شده‌اند. نتیجهٔ آزمون آفلاین به‌هیچ‌وجه اثبات وضعیت سشن‌ها، تماس یا حذف‌شدن حساب تلگرام در سرور نیست.

</div>

---

## نسخهٔ ۲.۳.۲۱ — قطع زنجیرهٔ بررسی پس از چند ۴۰۶ زنده

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۲ — کد شاخه؛ نسخهٔ ۲.۳.۲۰، commit `5a8e307`، روی سرور گزارش شد؛ ۲.۳.۲۱ هنوز مستقر نشده است.

- گزارش زنده پس از ارتقا: پروب ردیف‌های `16` و `17` به‌ترتیب با **استثنای تایپ‌شدهٔ** `AuthKeyDuplicated` روبه‌رو شد. دو بار کلیک گروهی در `۱/۲۴` و `۱/۲۳` متوقف شد؛ بقیهٔ **۲۲ کلید** در آن دو اجرا بررسی نشدند. هر پاسخ تایپ‌شده طبق تلگرام کلید همان سشن را باطل می‌کند، نه حساب را. منشأ اتصال موازی روشن نیست؛ یک‌پردازه‌بودن ربات/قفل DB یا تفاوت کلیدها در DB تمام مصرف‌کنندگان خارجی/اتصال‌های دیگر را رد نمی‌کند. امکان دارد خودِ شروع پروب در حضور مصرف‌کنندهٔ دیگر خطرآفرین باشد. **توصیهٔ قبلی به شروع مجدد بررسیِ بقیه پس از هر ۴۰۶، با این شواهد ایمن نیست و پس گرفته می‌شود.**
- حالا اگر حتی **یک ردیف** با نشانگر ذخیره‌شدهٔ بررسی ۴۰۶ در همان ربات باقی باشد، دکمهٔ بررسی گروهی فقط پیام توقف و IDهای نشان‌دار را نشان می‌دهد و هیچ اتصال تازه‌ای باز نمی‌کند. تأیید پنج‌دقیقه‌ایِ قدیمی هم هنگام اجرا دوباره کنترل می‌شود؛ کارگرِ درحال‌اجرا پیش از *هر* اتصال دوباره وجود نشانگر را می‌سنجد. گارد از وضعیت DB خوانده می‌شود و پس از ری‌استارت هم برقرار است. زمان/cooldown یا کلیک مجدد آن را رفع نمی‌کند؛ ورود تازه با شماره و کد/رمز دومِ همان حساب و بررسی علت، مسیر احیاست. دکمهٔ پیش‌نمایش/حذف **فقط موارد با شاهد تایپ‌شدهٔ معتبر و تأیید جداگانه** همچنان فعال است؛ هیچ ردیفی خودکار حذف/فعال نمی‌شود.
- اگر ۴۰۶ یا قطع نامطمئن در آخرین نامزد رخ دهد، نتیجه هنوز «توقف ناایمن» است، نه موفقیت بررسی. چک اسپمِ زمان‌بندی‌شده هنگام تعمیرات سراسری (از جمله تغییر تعمیرات **وسط** کار) از بازکردن کلیدهای بعدی خودداری می‌کند؛ فعال‌بودن قبلی آن **به معنی اثبات منشأ این ۴۰۶ها نیست**. این تغییرها **گارد جلوگیری از خسارت بیشتر** هستند، نه اثبات سلامت ۲۲ کلید دیگر و نه راه دورزدن OTP/2FA؛ نمی‌توان از این لاگ‌ها منشأ دقیق تداخل را ثابت کرد. **۴۰۲ تست آفلاین: ۴۰۱ موفق، ۱ skip**؛ هیچ کدام اتصال زندهٔ سشن‌های سرور را آزمایش نکرده‌اند.

</div>

---

## نسخهٔ ۲.۳.۲۰ — ورود دوبارهٔ کلید باطل‌شده، بدون پروب مجدد

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۲ — کد این شاخه؛ نسخهٔ ۲.۳.۱۹ روی سرور اجرا می‌شود، ۲.۳.۲۰ هنوز مستقر نشده است.

- **اصلاح مهم برداشت قبلی:** طبق [مستندات تلگرام](https://core.telegram.org/api/errors)، خطای *تایپ‌شدهٔ* `AUTH_KEY_DUPLICATED` کلید سشن را باطل می‌کند و ورود تازه لازم دارد؛ حساب تلگرام لزوماً حذف نشده است. متن تاریخیِ ۴۰۶/تطبیق متن خطا به‌تنهایی همان اثبات نیست. ادعاهای نسخه‌های قدیمی که این پاسخ را «کلید سالم در جای دیگر» یا «ابطال نامعلوم» معرفی می‌کردند غلط بودند.
- رخداد واقعی ردیف `13` در `۱/۲۵` همین خطای تایپ‌شده بود. در ممیزی خواندنی، ردیف و نشانگر ۴۰۶ باقی ماندند؛ کپی دیگری از کلیدش در DB این نصب یافت نشد. ۲۴ ردیف هنوز در آن اجرا بررسی نشدند؛ علت اولیهٔ اتصال‌های موازی از این شواهد معلوم نیست. **راه فوری حتی روی نسخهٔ ۲.۳.۱۹:** شمارهٔ دقیق ردیف `13` را از کارت اکانت بردارید و از «➕ افزودن اکانت (شماره)» با کد ورود/رمز دوم، کلید تازه بسازید. شماره و ربات یکسان ردیف را با همان ID به‌روز می‌کنند؛ شمارهٔ متفاوت ممکن است ردیف تازه بسازد. OTP/2FA باید فقط در جریان ورود خود ربات وارد شود، نه این گفتگو.
- در کد جدید، ردیف `inactive` با نشانگر ذخیره‌شدهٔ بررسی ۴۰۶ **هیچ‌وقت همان کلید را دوباره پروب نمی‌کند**؛ کارت اکانت و منوی حذف هم راهنمای ورود دوباره می‌دهند، نه دکمهٔ پروب. دکمه‌های قدیمی دریافت کد/بررسی اسپم/رفرش/ویرایش پروفایل/حذف معمولی روی ردیفِ قرنطینه‌شده اتصال یا حذفی انجام نمی‌دهند. سشن/ردیف قدیمی خودکار حذف نمی‌شوند. ورود با شمارهٔ یکسان نشانگر خطای قبلی را پاک و ردیف را فعال می‌کند؛ پیام خروجی روشن می‌کند ردیف به‌روز شد یا ردیف جدید ساخته شد. ورود با شماره هنگام فعال بودن `USE_PROXY` نیز از SOCKS5 پیکربندی‌شدهٔ ربات استفاده می‌کند.
- **یادداشت تاریخی؛ دستور زیر منسوخ است:** در زمان انتشار ۲.۳.۲۰ تصور می‌شد پس از احیای ردیف ۱۳ بررسی مرحله‌ای ۲۴ ردیف با توقف در ۴۰۶ تازه ممکن باشد. رخداد ردیف‌های ۱۶ و ۱۷ نشان داد **ادامهٔ بررسی گروهی خطرناک است و نباید انجام شود**. حذف همچنان فقط پس از شاهد معتبر، پیش‌نمایش و تأیید جداگانه مجاز است. **۳۹۳ آزمون آفلاین: ۳۹۲ موفق، ۱ skip**؛ آزمون آفلاین و این اصلاح **به‌تنهایی** سشن یا تماس/تسویهٔ واقعی را سالم نمی‌کنند.

</div>

---

## نسخهٔ ۲.۳.۱۹ — جلوگیری از پروب دوبارهٔ ۴۰۶ و هم‌پوشانی شروع بررسی

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۲ — کد شاخهٔ `arena/01a0ccf5-tgcallbot`؛ روی سرور کاربر از این محیط عملیاتی انجام نشده است.

- گزارش تازه: دو پیام شروع `۰/۲۵` و توقف ایمنِ `۱/۲۵` با یک ۴۰۶. این اجرا **فقط نخستین سشن را بررسی کرد**؛ صفر شاهد حذف، نتیجهٔ نامشخصِ ۲۴ سشن باقی‌مانده را تعیین نمی‌کند. دو پیام شروع، منشأ ۴۰۶ یا وجود دو پردازه را اثبات نمی‌کند.
- پس از ۴۰۶ در پروبِ یک ردیف `inactive` و قطع تأییدشده، نشانگر ۴۰۶ِ فاقد مجوز حذف با CAS روی همان bot/status/ciphertext/وضعیت قبلی ثبت می‌شود؛ ردیف یا سشن پاک/فعال/باطلِ تأییدشده نمی‌شود. برنامه‌ریز بررسی گروهی همهٔ نشانگرهای ۴۰۶ تاریخی/تازه را مستقل از گذر زمان کنار می‌گذارد. مسیر تک‌اکانتیِ با تأیید جداگانه و حداقل cooldown یا ورود مجدد با شماره باقی می‌ماند؛ بدون شناخت مالکیت، آن مسیر را هم کورکورانه تکرار نکنید. رخداد ۴۰۶ نسخهٔ قبلی برای `inactive` احتمالاً ثبت نشده و ارتقا به‌تنهایی آن کلید را پسینی قرنطینه نمی‌کند.
- برای جلوگیری از هم‌پوشانی پیش‌بررسیِ تأییدهای هم‌زمانِ دو ادمین در **همین پردازه**، شروع بررسی قبل از اولین `await` رزرو می‌شود؛ این جایگزین عیب‌یابی مصرف‌کنندهٔ خارجی نیست. [فرمان فقط‌خواندنیِ سانسورشده](docs/deploy-final.fa.md) اکنون بازهٔ صحیح `2026-09-24 09:23–09:35 UTC` و تعداد رخدادهای شروع/قفل را نشان می‌دهد. **۳۸۵ آزمون آفلاین اجرا شد: ۳۸۴ موفق، ۱ skip**. بدون دیدن لاگِ همان لحظه، منشأ ۴۰۶ هنوز اثبات نشده است؛ تست آفلاین هم سلامت واقعی حساب/تماس را تأیید نمی‌کند.

</div>

---

## نسخهٔ ۲.۳.۱۸ — علت‌یابی نتیجهٔ صفرِ بررسی و توقف خطاهای تکراری

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۲ — کد شاخهٔ `arena/01a0ccf5-tgcallbot`؛ هیچ عملیات سروری از این محیط انجام نشده است.

- بازخورد کاربر نشان داد پیام `۲۰/۲۵` با ۲۰ مورد «نامطمئن»، بدون تفکیک خطای شبکه، قفل سشن، ۴۰۶، ۴۰۱ مبهم، تغییر قبل از اتصال یا قطع نامطمئن نمایش داده می‌شد؛ سپس منوی صفر، گمراه‌کننده به نظر می‌رسید. `۲۰/۲۵` **پایان** بررسی نیست. نسخهٔ جدید علت‌های بی‌خطر و تجمعیِ نامطمئن‌ها را در پیشرفت/نتیجه/منوی آخرین بررسی نشان می‌دهد؛ دلیل واقعی همان اجرای قبلی هنوز بدون لاگ سرور معلوم نیست.
- در اولین تداخل `AUTH_KEY_DUPLICATED` یا قطع نامطمئن، و پس از سه نتیجهٔ نامطمئن هم‌نوع پیاپی، بررسی مرحله‌ای **قبل از سشن‌های بعدی** متوقف و درخواست بررسی اپراتور می‌کند. این گارد از ۲۵ تلاش بی‌ثمر یا خطرناک در خطای مشترک جلوگیری می‌کند، اما هیچ شاهد حذف جعل نمی‌کند و ردیفی را خودکار حذف نمی‌کند. همچنین کلاینت‌های موقتِ سلامت/بررسی مانند کلاینت ویس وقتی `USE_PROXY` فعال است از همان پیکربندی SOCKS5 استفاده می‌کنند؛ مسیر مستقیمِ قبلی **ممکن است** علت خطای شبکهٔ دسته‌جمعی بوده باشد، اما بدون لاگ سرور نمی‌توان آن را علت قطعی اجرای گزارش‌شده دانست. منطق حفظ سشن سالم و حذف فقط با شاهد تایپ‌شده، پیش‌نمایش و تأیید دوم نسخهٔ پیشین بدون تغییر ماند.
- [راهنمای استقرار](docs/deploy-final.fa.md) فرمان فقط‌خواندنیِ خلاصه‌سازی شمار نوع خطا در لاگ بازهٔ گزارش‌شده را مستقیماً دارد؛ متن خام لاگ، شناسه، شماره و سشن چاپ نمی‌شوند. بکاپ و ممیزی سفارش/پرداخت پیش از بازآفرینی کانتینر همچنان الزامی‌اند. **۳۸۲ آزمون آفلاین اجرا شد: ۳۸۱ موفق، ۱ skip**؛ تست نتیجه‌های تجمیعی، توقف ایمن خطاها و بی‌نشت بودن فرمان لاگ اضافه شد. تست آفلاین یا مشاهدهٔ منو، سلامت واقعی حساب‌ها و تماس را اثبات نمی‌کند.

</div>

---

## نسخهٔ ۲.۳.۱۷ — بررسی مرحله‌ایِ سشن سوخته و حذف همهٔ موارد اثبات‌شده

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۲ — کد شاخهٔ `arena/01a0ccf5-tgcallbot`؛ وضعیت واقعی پردازه و حساب‌های سرور بعد از این تغییر هنوز تأیید نشده است.

- درخواست سوپرادمین برای «بررسی سشن‌های خارج‌شده یا حساب‌های دلیت‌شده و حذف آن‌ها از لیست/DB» پیاده شد. دکمهٔ «🗑 حذف همهٔ تأییدشده‌ها (۰)» **همیشه** روی منوی شیشه‌ای دیده می‌شود؛ وقتی صفر است چیزی حذف نمی‌شود و مسیر بررسی پیشنهاد می‌شود. «🧪 بررسی مرحله‌ای همهٔ سوخته‌های غیرفعال» پیش‌نمایش/تأیید یک‌بارمصرف، وضعیت، توقف و گزارش نتیجه دارد؛ کار در همان پردازهٔ ربات و فقط **یکی‌یکی** انجام می‌شود، نه یک اتصال/حذف دسته‌جمعیِ بی‌گارد.
- بررسی با تعمیرات سراسری، نبود سفارش فعال/نزدیک (قبل و درست پیش از هر اتصال)، سقف ۱۰۰ نامزد/۵۰۰۰ ردیف، تفکیک auth-key واقعی در ربات‌های اصلی/نمایندگی، رد سشن ناخوانا/مشترک، کنترل مهلت ۴۰۶ و fingerprint همان ciphertext محدود است. ۴۰۶ `active` فقط مسیر تک‌اکانتی دارد. پروب سالم پس از قطع قطعی می‌تواند همان حساب را فعال کند. اتصال نامطمئن، ۴۰۶، ban، متن تاریخی یا ۴۰۱ عمومی هیچ مجوز حذفی نمی‌سازند.
- دو نشانگر متمایز فقط پس از پاسخ تایپ‌شده و قطع تأییدشده ساخته می‌شوند: `USER_DEACTIVATED` برای **حذف حساب** و `SESSION_REVOKED`/`SESSION_EXPIRED`/`AUTH_KEY_UNREGISTERED`/`AUTH_KEY_INVALID` برای **غیرقابل‌استفاده‌شدن همان سشن** (حساب تلگرام ممکن است با ورود تازه پابرجا باشد). خودِ بررسی ردیفی پاک نمی‌کند. حذف یک مورد یا همهٔ موارد اثبات‌شده پیش‌نمایش ID/نوع، تأیید دوم، بکاپ و تراکنش با بررسی دوبارهٔ وضعیت/ربات/سشن/نشانگر/تعمیرات/سفارش می‌خواهد. سشن‌های ۲۵ حساب تاریخی با برچسب صرف `inactive` خودکار حذف نمی‌شوند.
- **۳۷۵ آزمون آفلاین اجرا شد: ۳۷۴ موفق، ۱ skip**؛ SQLite و پروب‌های mock تفکیک RPC، جلوگیری از حذف قدیمی‌ها و کلید مشترک، توقف/expiry، مسیر منوی صفر تا حذف گروهی و حفظ سشن سالم را پوشش می‌دهند. این نتیجه تماس واقعی Telegram، وضعیت نسخهٔ درحال اجرای سرور یا نتیجهٔ مالی را اثبات نمی‌کند.

</div>

---

## نسخهٔ ۲.۳.۱۶ — منوی شیشه‌ای عملیاتی حذف حساب دلیت‌شده

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۲ — اصلاح روی شاخهٔ `arena/01a0ccf5-tgcallbot`؛ هنوز هیچ تست زندهٔ Telegram/DB سرور انجام نشده است.

- منوی سوپرادمین، حتی با شمار تأییدشدهٔ صفر، دکمه‌های شیشه‌ای انتخاب صفحه‌بندی‌شدهٔ حساب مشکوک، رفرش و بازگشت دارد؛ دیدن فهرست **هیچ اتصال زنده‌ای باز نمی‌کند**. پس از انتخاب فقط یک حساب، یک تأیید پنج‌دقیقه‌ای و یک‌بارمصرف بر اساس ربات/ادمین/چت/اثر انگشت سشن لازم است.
- بررسی تک‌اکانتی در همان پردازهٔ اصلی با قفل مالکیت سشن اجرا می‌شود؛ پیش از آن تعمیرات سراسری و نبود سفارش فعال/نزدیک کنترل می‌شوند. اگر حساب معتبر و اتصالش قطع شد، همان ردیف می‌تواند فعال شود؛ تنها پاسخ تایپ‌شدهٔ `USER_DEACTIVATED` با قطع تأییدشده آن را برای منوی حذف واجد شرایط می‌کند. **inactive/۴۰۶/SESSION_REVOKED تاریخی اجازهٔ حذف یا بررسی انبوه نیست.**
- حذف **فقط همان حساب بررسی‌شده** یا مجموعهٔ همهٔ حساب‌های تأییدشده با دکمهٔ مجزا، به پیش‌نمایش، تأیید دوم و تراکنش DB با بازبینی نشانگر/سشن/تعمیرات/سفارش محدود است. هیچ سشن تاریخی به‌طور خودکار حذف یا وضعیتش تغییر نمی‌کند. [`راهنمای ایمنی سشن`](docs/session-safety.fa.md) و [`دستورهای استقرار`](docs/deploy-final.fa.md) به‌روز شده‌اند.
- **۳۵۶ آزمون آفلاین اجرا شد: ۳۵۵ موفق، ۱ skip**؛ مسیر شیشه‌ایِ شمار صفر، صفحه‌بندی، انتخاب/تأیید تک‌اکانتی، شکست پیش‌شرط، تغییر کلید، RPC تایپ‌شده و حذف تراکنشی را پوشش می‌دهند. این‌ها **اثبات کارکرد منو در ربات زنده یا سالم‌بودن ۲۵ سشن سرور نیستند**.

</div>

---

## نسخهٔ ۲.۳.۱۵ — تکمیل سازگاری عملیاتی و ایمنی سفارش/سشن

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۲ — کد شاخهٔ `arena/01a0ccf5-tgcallbot`؛ نصب واقعی روی سرور و سلامت ۲۵ سشن تاریخی هنوز تأیید نشده است.

- ورود ترتیبیِ تک‌join در هر سفارش و ریکاوری، فاصلهٔ بعد از پایان ورود با اولویت ضداسپم، پیش‌گرم‌سازی اختیاری، شانس دوم محدود فقط برای خطاهای گذرا و توقف محافظه‌کارانهٔ timeout اضافه شد. سقف‌ها **تعداد حساب واقعی یا قیمت پلن را دستکاری نمی‌کنند**.
- `VOICE_SILENCE_MODE=media|auto|listener`، listener آزمایشی با تأیید مستقل حضور و binding و fallback به media، جمع‌آوری کلاینت‌های idle، گزارش RSS و حد نرم حافظه پیاده‌سازی شد؛ ۴۰۶ هرگز fallback join یا retry خودکار نمی‌شود.
- نشانگر قرنطینهٔ ۴۰۶ در DB ماندگار، بدون حذف ردیف/سشن است و از تخصیص جدید جلوگیری می‌کند. بررسی دستی تک‌اکانتی پس از cooldown، با تأیید هویت و قطع اتصال قطعی و compare-and-swap کلید/زمان نشانگر را برمی‌دارد؛ برچسب حذف واقعی `USER_DEACTIVATED` و منوی سوپرادمین از ۲.۳.۱۴ باقی‌اند.
- `ORDER_LINK_MODE` و اعتبارسنجی پیوند/مقصد یکسان (شامل ذخیرهٔ URL واقعی `text_link` پنهان)، سقف سراسری سفارش‌های pending/running در تراکنش خرید و claim زمان‌بندی‌شده، رد خرید بدون برداشت وجه در تعمیرات و fail-closed بارگذاری پرچم تعمیرات **پس از** بازیابی persistence اضافه شد. انتشار هم‌زمان ربات نمایندگی و تاگل تعمیرات هماهنگ‌اند. حد منابع Compose از `BOT_MEM_LIMIT`/`BOT_CPU_LIMIT` خوانده می‌شود.
- هنگام توقف تماس، idle reaper دیگر کلاینت را در میانهٔ خروج/پرس‌وجوی native قطع نمی‌کند؛ ردیف‌های زمان آخرین استفادهٔ کلاینت ناموجود در حافظه باقی نمی‌مانند. خطای HTML/پیوند پرداخت نمی‌تواند اسکریپت تزریق کند؛ هدایت فقط به میزبان‌های HTTPS دو درگاه رسمی محدود است. لینک‌های تاریخی ساخته‌شده توسط همین کدها سازگارند، اما لینک‌های ناشناختهٔ pending باید پیش از استقرار بررسی شوند.
- گارد استقرار به‌جای رد صرف وجود کلیدهای قدیمی، مقادیر عملیاتی را پیش از Docker/backup و بدون چاپ اسرار اعتبارسنجی می‌کند؛ اگر پردازهٔ اصلی ربات پس از `up` تازه شروع نشده باشد، نسخهٔ خوانده‌شده در `docker exec python` را به‌اشتباه موفقیت تلقی نمی‌کند.
- پس از پیش‌پرواز ناموفق سرور: گارد اکنون قبل از هر Docker **Git کثیف/فایل ناشناس** را رد و بعد از build دوباره کنترل می‌کند؛ پرداخت pending ایجادشده در ۳۰ دقیقهٔ اخیر یا با زمان نامعلوم نیز قبل و بعد از build مانع استقرار می‌شود. [راهنمای نصب](docs/deploy-final.fa.md) برای گزارش واقعی ۱۴ فایل عادیِ **صفر بایتی** (حتی dump نامعتبرِ صفر بایتی) فرمان قرنطینهٔ **بدون prompt**، با whitelist دقیق و حفظ فایل‌ها بیرون پروژه دارد؛ prompt قدیمی در paste چندخطی تأیید را مصرف می‌کرد و هیچ فایلی منتقل نمی‌کرد. ممیزی فقط‌خواندنی نشان داد ۷۷ پرداخت pending همگی قدیمی‌تر از ۲۴ ساعت‌اند، ۵۲ مورد زرین‌پال URL ندارند، پرداخت تازه صفر است، و ledger جدید برای سفارش ۸۴۶ ردیفی نشان نداده است؛ **این‌ها اصلاح/تسویه نشده‌اند** و هنوز به تأیید مالی نیاز دارند. **۳۴۱ آزمون آفلاین اجرا شد: ۳۴۰ موفق، ۱ skip**؛ بررسی نحوی و گارد `.env.example` هم گذشتند. **این نتیجه اتصال واقعی Telegram/UDP، وضعیت سفارش/ledger یا اعتبار سشن‌های سرور را ثابت نمی‌کند**. دستورات نصب فقط پس از بررسی انسانی پیش‌شرط‌ها قابل اجرا هستند.

</div>

---

## پیش‌نویس ۲.۳.۱۴ — گارد استقرار و ممیزی سازگاری

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۱ — مبنای این نسخه ۲.۳.۱۲ است؛ حفظ فایل‌ها و توابع آن **به معنای پشتیبانی قابلیت‌های شاخه‌های تاریخی دیگر نیست**. گزینه‌های مهمی از `.env` عملیاتی (ورود ترتیبی، شانس دوم و listener) هنوز در این شاخه اجرا نمی‌شوند.

- [هشدار سازگاری](docs/env-compatibility.fa.md) و گاردی اضافه شد که اگر این تنظیمات در `.env` وجود داشته باشند، قبل از Docker/backup و بدون چاپ مقدارها استقرار را رد می‌کند. تنظیمات را فقط برای دور زدن گارد حذف نکنید.
- [پیش‌نویس راهنمای استقرار](docs/deploy-final.fa.md) اضافه شد؛
  مسیرهای قدیمی `git pull main` و شاخه‌های قدیمی از راهنماهای نصب اصلاح شدند.
- `deploy-warp.sh` دیگر قبل از اجرا `compose down` نمی‌زند و فرمان `down`
  را هم رد می‌کند. فقط پس از تأیید اپراتور، فعال‌بودن حالت تعمیرات در DB و
  **صفر بودن سفارش‌های `running`/`pending` و رزرو نزدیک** اجازهٔ استقرار دارد؛
  قبل از build بکاپِ قابل‌خواندن با دسترسی خصوصی **بیرون از پوشهٔ پروژه**
  می‌گیرد و پس از build دوباره وضعیت را چک می‌کند. در صورت خطا بدون خاموشی
  خودکار متوقف می‌شود. این گارد جای بررسی زندهٔ سفارش ۸۴۶ را نمی‌گیرد.
- Docker build دیگر backupهای محلی یا فایل‌های تنظیمات خصوصی را کپی نمی‌کند.
  نصب روی سرور واقعی انجام نشده است؛ تست آفلاینِ گارد استقرار جای سلامت تماس
  و سشن‌های واقعی را نمی‌گیرد.
- منوی تازهٔ سوپرادمین برای **فقط حذف اکانت‌هایی که تلگرام حذف حسابشان را
  صریحاً تأیید کرده** اضافه شد. نشانگر جدید فقط از `USER_DEACTIVATED` تایپ‌شده
  در بررسی زندهٔ تک‌اکانتی با قطع تأییدشده ساخته می‌شود؛ `BAN`، خطای ۴۰۶ و
  برچسب‌های تاریخی ۲۵ سشن غیرفعال واجد حذف انبوه نیستند. پیش‌نمایش/تأیید
  یک‌بارمصرف و بازبینی تراکنشی در حالت تعمیرات لازم است. کالبک حذفِ انبوه
  قدیمی و غیرفعال‌بودنِ آن حفظ شده است؛ [جزئیات](docs/session-safety.fa.md).

</div>

---

## نسخهٔ ۲.۳.۱۳ — تحویل شاخهٔ کامل ۲.۳.۱۲ همراه با اصلاحات سشن و تسویه

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۱ — بر پایهٔ commit `0a627e1` شاخهٔ ۲.۳.۱۲، نه شاخهٔ قدیمی `main` (۲.۲.۳).

- **حفظ امکانات:** ضداسپم، خروج زمان‌بندی‌شده، منو و لغو سفارش ادمین/کاربر،
  ایموجی پریمیوم، نمایندگی‌ها، گزارش‌ها، KYC، بازیابی تک‌اکانتی، قفل سشن و
  تونل WARP حفظ شده‌اند. هیچ ماژول/تابع عمومیِ نسخهٔ ۲.۳.۱۲ حذف نشده است.
  [فهرست و تطبیق امکانات](docs/full-version.fa.md).
- **ویس و سشن:** peer مخصوص هر اکانت نگهداری می‌شود؛ قطع مدیا، نبود اکانت در
  فهرست شرکت‌کنندگان و ابطال MTProto یکی محسوب نمی‌شوند. خطای موقتِ موتور
  هرگز دلیل بازسازی سراسری یا بیرون‌انداختن سفارشِ دیگر نیست؛ پایان یک سفارش
  اتصال سفارش‌های دیگر روی همان اکانت/چت را نگه می‌دارد. وضعیت رسانه در لاگ
  از شمارندهٔ حضور پایدار جداست؛ DNS/UDP-53 آزمایش مدیای تلگرام نیست.
- **سیاست سفارش:** ظرفیت کمتر، سفارش ۵۰تایی را متوقف نمی‌کند و قیمت را به
  نسبت اکانت‌ها کم نمی‌کند؛ مبنا قیمت کامل پلن و مدت واقعی از `started_at` است.
  بدون حتی یک اکانت واجدشرایط از ابتدا خرید انجام نمی‌شود؛ اگر هیچ joinی موفق
  نشود، مسیر شکست با عودت اتمیک و یک‌بارمصرف تسویه می‌شود.
- **کیف پول و زمان‌بندی:** خرید/کسر موجودی/ثبت تراکنش، عودت لغو و شارژ
  تأییدشدهٔ درگاه هر کدام اتمیک هستند. کلیک تکراری پول دوباره کسر نمی‌کند؛
  رقابت لغو با جاب سفارش زمان‌بندی‌شده دیگر سفارش تسویه‌شده را دوباره اجرا
  یا به‌عنوان «شروع شده» اعلام نمی‌کند. ساخت فاکتور یا کسرِ تأییدنشده ادعا
  نمی‌شود؛ در صورت شکست شروع executor، شناسهٔ سفارش به خریدار اعلام می‌شود.
- **ایمنی اجرا:** انتشار پورت PostgreSQL و Redis در Compose فقط روی
  `127.0.0.1` است. ابزار خلاصهٔ رخدادهای تماس بدون نمایش سشن اضافه شد.

**محدودیت مهم:** این نسخه در محیط آفلاین آزموده شده؛ سلامت سشن‌های واقعی،
رسانهٔ UDP و وضعیت سفارش ۸۴۶ از راه دور تأیید نشده است. در `main` ادغام و روی
سرور مستقر نشده؛ قبل از استقرار، [هشدار سفارش فعال](docs/session-incident.md)
و برنامهٔ مهاجرت را بخوانید.

</div>

---

## نسخهٔ ۲.۳.۱۲ — 🔬 تشخیص دقیق‌تر علت «۱ فعال از ۲۶» و جلوگیری از غیرفعال‌سازی اشتباه

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۱

- با آزمون رگرسیون ثابت شد `FloodWait:401` (۴۰۱ **ثانیه** انتظار) در مسیر
  سفارش اشتباهاً با خطای احراز هویت RPC ۴۰۱ یکی گرفته و سشن را `dead` می‌کرد.
  طبقه‌بندی خطا در سفارش، موتور ویس، بررسی سلامت و پروبِ بازیابی اصلاح شد.
- غیرفعال‌سازی فقط برای خطای صریح احراز هویت و به شکل اتمی برای **همان
  ciphertext ذخیره‌شده هنگام خطا** انجام می‌شود؛ کلید تازه‌ای که هم‌زمان
  دوباره لاگین شده غیرفعال نمی‌شود. در دیتابیس برچسب ثابتِ بدون متنِ خطا
  ثبت می‌شود؛ ورود جدید هم پرچم `dead` قدیمی را به `unknown` برمی‌گرداند.
- کپی Session String به نمایندگی (حتی callbackهای قدیمی) بسته شد. ابزار
  `tools/session_audit.py` فقط‌خواندنی و بدون اتصال به Telegram است: آمار
  وضعیت و دلیل تاریخی، قابلیت رمزگشایی و کلیدهای مشترک بین ردیف‌ها را
  بدون افشای شماره، سشن یا اثر انگشت در خروجی خلاصه می‌کند.
- هیچ ردیف قدیمی به‌صورت گروهی فعال نمی‌شود. **علت تاریخیِ هر یک از ۲۵
  ردیف و اعتبار فعلی کلیدها تا دریافت خروجی سرور/پروب امنِ تک‌اکانتی
  نامعلوم است.** [راهنمای ممیزی و بازیابی](docs/session-safety.fa.md).

</div>

---

## نسخهٔ ۲.۳.۱۱ — 🧪 بازیابی امن و تک‌اکانتیِ وضعیت‌های تاریخی «غیرفعال»

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۱

- وضعیت ثبت‌شدهٔ ۲۵ اکانت `inactive/dead` به معنی اثبات ابطال ۲۵ سشن نیست؛
  نسخه‌های قدیمی گاهی ۴۰۶ را اشتباهاً به عنوان «سشن مرده» ذخیره می‌کردند.
  منوی سلامت اکنون این عدم قطعیت را روشن می‌کند و دکمهٔ بازیابی هر اکانت را
  جداگانه، با هشدار و تأیید دو مرحله‌ای، در کارت همان اکانت می‌گذارد.
- فقط `get_me()` زنده **و سپس قطع تأییدشدهٔ اتصال** اجازهٔ فعال‌سازی می‌دهند.
  حالت‌های ۴۰۶، ابطال صریح ۴۰۱، تایم‌اوت، مشغول‌بودن کلید و قطع نامطمئن
  هیچ تغییری در دیتابیس ایجاد نمی‌کنند. بازیابی داخل پردازهٔ اصلی و با محافظ
  مالکیت auth key اجرا می‌شود، نه از اسکریپت یا پردازهٔ جداگانه.
- UPDATE دیتابیس به شناسه، ربات، وضعیت غیرفعال و **عین سشنِ تست‌شده** محدود
  است تا تغییر هم‌زمان سشن باعث فعال‌شدن کلید تست‌نشده نشود. پرچم تاریخی
  `spam_status=dead` به `unknown` تبدیل می‌شود، نه `clean`؛ وضعیت اسپم از
  `get_me()` قابل استنتاج نیست و دلیل قدیمی برای بررسی بعدی حفظ می‌شود.
- دکمه‌ها و callbackهای قدیمیِ سینک و حذف **انبوه** اکانت‌های غیرفعال تا
  روشن‌شدن اعتبار سشن‌ها غیرفعال هستند؛ حذف تک‌اکانتی باقی است. تست‌های
  آفلاین مسیر تأیید، قطع اتصال، قرنطینه و شرط دیتابیس را پوشش می‌دهند.

[راهنمای بازیابی](docs/session-safety.fa.md) — صحت سشن‌های واقعی فقط روی سرور
با بررسی کنترل‌شدهٔ تک‌اکانتی مشخص می‌شود؛ این نسخه کلیدِ واقعاً باطل‌شده را
احیا نمی‌کند و جلوی برنامهٔ شخص ثالثِ خارج از محافظ ربات را نمی‌گیرد.

</div>

---

## نسخهٔ ۲.۳.۱۰ — 🔒 جلوگیری از تداخل کلید سشن در همان یک پردازه

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۱

- شناسایی یک ریشهٔ مستقل از «اجرای دو ربات»: کپی سشن به ردیف‌های نمایندگی با
  `account_id` متفاوت و **یک auth key مشترک**، حتی در یک پردازهٔ واحد می‌توانست
  دو اتصال هم‌زمان بسازد. رزرو اکنون بر اساس اثرانگشت auth key است؛ فقط پس از
  قطع تأییدشده آزاد می‌شود و TTL دیگر اتصال زنده را آزاد نمی‌کند.
- اشکال ورود با شماره: کلاینتِ فقط-`connect()` با `stop()` قطع نمی‌شد، اما همان
  کلید در دیتابیس ذخیره می‌شد. اکنون `disconnect()` قطعی پیش از ذخیره الزامی
  است؛ import سشن و مسیرهای warmup/join/cancel/shutdown هم از cleanup امن و
  قرنطینهٔ قطع نامطمئن استفاده می‌کنند.
- قفل تک‌نمونه‌ای فایل از مسیر ثابت پروژه استفاده می‌کند؛ قفل advisory
  PostgreSQL نیز پیش از اتصال به اکانت‌ها، بین نمونه‌های **نسخهٔ جدید** با
  دیتابیس مشترک برقرار می‌شود. از دست‌رفتن قفل، فرایند را fail-closed می‌بندد.
- تشخیص ۴۰۶ فقط برای `AUTH_KEY_DUPLICATED` است، نه هر کد ۴۰۶. برای حفظ استخر
  اکانت‌ها غیرفعال‌سازی حدسی انجام نمی‌شود، اما ۴۰۶ هیچ تضمینی دربارهٔ
  **معتبرماندن** کلید نمی‌دهد؛ کلید باطل‌شده نیازمند ورود دوباره است.
- تست‌های آفلاین برای هم‌کلیدیِ کپی نمایندگی، قطع/لغو اتصال، قفل دیتابیس و
  جداسازی ۴۰۶ از ابطال صریح اضافه شدند.

**اصلاح برداشت نسخهٔ ۲.۳.۹:** در توضیح تاریخیِ آن نسخه، «تمام کلیدها سالم‌اند»
و «حتماً سرور دیگری وصل است» نتیجه‌گیری قطعی از گزارش ۴۰۶ بود؛ آن گزارش
چنین چیزی را اثبات نمی‌کرد. همچنین لاگ راه‌اندازیِ سرور به‌تنهایی برای نسبت
دادن خطا به یک ریشهٔ مشخص کافی نیست. [راهنمای استقرار و بازیابی](docs/session-safety.fa.md).

</div>

---

## نسخهٔ ۲.۳.۹ — 🛡 پایان «غیرفعال‌شدن خودکار»: 406 دیگر اکانت را نمی‌سوزاند

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۱

**تشخیص ماجرا (گزارش سینک: ۲۵/۲۵ «فعال در مکان دیگر (406)» و ۰ نیازمند
لاگین مجدد):** همهٔ کلیدها **سالم‌اند** (صفرِ relogin_required ثابتش کرد) —
مشکل این بود که هم‌زمان یک اتصالِ زندهٔ دیگر جایی با همان کلیدها کار می‌کرد؛
ولی منطق قدیمی 406 را «کلید باطل» می‌دانست و اکانت را فوراً **inactive**
می‌کرد. نتیجهٔ غلط: استخر ۲۵تایی همه «غیرفعال» شد و سفارش‌ها فقط ۱ اکانت
می‌دیدند. AUTH_KEY_DUPLICATED یعنی «کسی الآن با این کلید وصل است»، نه «کلید
مرده».

**قانون جدید (حالتی که کاربر خواست):** اکانت **فقط** با مرگ واقعیِ کلید
(`SESSION_REVOKED` / `AUTH_KEY_UNREGISTERED` / `AUTH_KEY_INVALID` /
`USER_DEACTIVATED` / 401 / Unauthorized — نسخه‌های CamelCase Kurigram هم
پوشیده) غیرفعال می‌شود. هیچ مسیر دیگری — نه 406، نه شبکه کند، نه کرش —
حق غیرفعال‌کردن خودکار ندارد.

**سه محل که اصلاح شدند:**
1. `voice_call_manager._mark_session_dead` — دیسپچر شد: قبل از inactive
   نشانهٔ مرگ واقعی لازم است؛ در غیر این صورت فقط یادداشت نرم «cooldown» +
   لاگ هشدارِ راهنما (نمونهٔ بیگانه/سرور قدیمی باید خاموش شود).
2. `order_executor` — هم در تلاشِ تکی، هم در موج: 406 اکانت را فقط برای
   **همان سفارش** کنار می‌گذارد (هشدار «transient, NOT disabled») و شمارندهٔ
   ۵-متوالیِ خودایستِ سیلاب 406 را حفظ می‌کند؛ دیگر `_mark_account_dead`
   صدا نمی‌زند.
3. `health_checker` — بلوکِ غیرقابل‌دسترسیِ مرده (بعد از return) بازنویسی
   شد؛ نتیجهٔ موفق دوباره ذخیره می‌شود؛ غیرفعال‌سازی فقط با مرگ واقعی و هرگز
   نه با 406.

**سینک مجدد هم محافظتی‌تر شد:** پس از ۵ پروبِ متوالیِ 406، پروب‌های باقی‌مانده
متوقف می‌شوند (جنگیدن با کلیدِ در‌حال‌استفاده هر دو طرف را می‌سوزاند) و
گزارش، راهنمای دقیق «نمونهٔ بیگانه کجاست» (سرور قدیمی روشن / stray / فروشندهٔ
سشن چندفروش) و راه‌حل قطعی «لاگین مجدد = کلید تازه» را می‌دهد.

**تست‌های رگرسیون:** `NeverAutoDisableOn406Tests` — گیت fatal در vcm،
health-checker فقط-fatal، wave-branch 406 بدون dead-mark، توقف محافظتی resync.

</div>

---

## نسخهٔ ۲.۳.۸ — 🚇 تونل کامل WARP برای صدا: مدیا/UDP ویس‌کال هم از WARP می‌گذرد

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۱

**ریشهٔ «ghost: media connection missing»:** ایمیج `caomingjun/warp` به‌حالت
پیش‌فرض **فقط پروکسی SOCKS5** می‌سازد و تونل لایهٔ ۳ (TUN) برقرار نمی‌کند.
سیگنالینگ MTProtoِ کلاینت‌ها چون پروکسی SOCKS5 ست داشت از WARP رد می‌شد
(برای همین join می‌خورد)، اما **موتور مدیا ntgcalls هیچ پروکسی‌ای نمی‌فهمد**
و بسته‌های UDP/WebRTC ویس‌کال **مستقیم از IP هاست** خارج می‌شدند — یعنی مسیر
فیلترشده → مدیا هرگز وصل نمی‌شد → اکانت «روح» (حاضر بی‌صدا) می‌ماند و
تلگرام در تلاش‌های rejoin پیاپی `GROUPCALL_ADD_PARTICIPANTS_FAILED` می‌داد.

**راه‌حل:** گذر به **NAT mode** رسمی warp-docker (`WARP_ENABLE_NAT=1`):
کلاینت با `warp-cli mode warp` اینترفیس `CloudflareWARP` و default route را
می‌سازد و چون ربات در همان فضای شبکه اجراست، **کل ترافیکش — از جمله UDP
ویس‌کال — از تونل WARP عبور می‌کند.** sysctlهای `ip_forward`/IPv6 طبق سند
رسمی اضافه شد.

**سپر تشخیصی:**
- healthcheck سرویس warp حالا علاوه‌بر `warp=on` **وجود اینترفیس TUN** را هم
  اجباری می‌کند؛ پس اگر روزی تونل نیاید، ربات اصلاً استارت نمی‌شود (به‌جای
  کارِ ظاهراً-سالم با مدیای شکسته).
- `deploy-warp.sh` حالا هم «خروج مستقیم بدون پروکسی» را باید `warp=on` ببیند
  (همان مسیری که UDP می‌رود) و هم وجود TUN را گزارش/هشدار می‌دهد.

**تست‌های رگرسیون:** `WarpFullTunnelTests` — وجود `WARP_ENABLE_NAT=1` و
`ip_forward`، اجبار TUN در healthcheck، و network_mode مشترک bot با warp.

**نکتهٔ دیپلوی:** تغییر env/healthcheck است؛ یک‌بار `docker compose down`
و سپس `docker compose up -d --build` (یا `bash deploy-warp.sh`) لازم است.

</div>

---

## نسخهٔ ۲.۳.۷ — 🔒 قفل تک‌نمونه‌ای: دیگر دو کپیٔ ربات هم‌زمان اجرا نمی‌شوند

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۱

**یافتهٔ نهایی ماجرا:** خروجی `ps aux` سرور نشان داد پروسسِ
`root 733783 python main.py` (از ساعت ۱۹:۴۵) **مستقیم روی هاست، کنار
کانتینر داکر** در حال اجراست — دو نسخهٔ هم‌زمانِ ربات با سشن‌های مشترک =
پی‌نگ‌پانگ `AUTH_KEY_DUPLICATED` و ابطال پیاپی کلیدها (سفارش‌های ۸۳۴).
پس از کشته‌شدن نمونهٔ اضافی، اکانت سالم بدون مشکل join شد (سفارش ۸۳۶).

**راه‌حل دائمی در کد:** قفل OS-level (flock) روی
`data/.bot_instance.lock` — همان فایلی که به‌خاطر volume `.:/app` هم هاست
و هم کانتینر آن را می‌بینند:

- پروسسِ دوم (هر جایی: هاست، داکر، اسکریپت دیگر) به جای وصل‌شدن و سوزاندن
  سشن‌ها، با **هشدار بلند هر ۳۰ ثانیه در لاگ** صبر می‌کند تا نمونهٔ قبلی
  آزاد شود — و خودش به‌خودی‌خود دوباره قفل را می‌گیرد و ادامه می‌دهد.
- قفل با مرگ پروسس خودکار آزاد می‌شود؛ بعد از kill/reboot قفل بیایهٔ
  گیرکرده وجود ندارد.
- قبل از هر اتصال/دیتابیس اعمال می‌شود؛ روی پلتفرم بدون flock (ویندوز)
  fail-open است تا توسعه نشکند.

**یادآوری عملیاتی:** اگر در لاگ `🔒 یک نمونهٔ دیگر از ربات همین حالا در
حال اجراست` دیدی، یعنی یک کپیٔ دوم بالاست — با
`ps aux | grep "python main.py"` پیدایش و بکشش.

</div>

---

## نسخهٔ ۲.۳.۶ — 🕵️ تشخیص «سشن در مکان دیگر فعال است» + توقف خودکار موج سوختن

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۷/۰۱

**یافتهٔ میدانی (لاگ سفارش ۸۳۴):** ۱۵ اکانت از ۱۶، همگی **در اولین بستهٔ
handshake (`InvokeWithLayer`) ظرف کسری از ثانیه** با 406 رد شدند، ولی
اکانت ۱۱۲ سالم وصل و join شد. یعنی دیگر حرف از سیلاب اتصال/ریس نیست:
**این سشن‌ها همین حالا در یک پروسس/سرور/پنل دیگر «زنده و آنلاین» نگه
داشته می‌شوند** (اتصال نیمه‌مردهٔ crash حداکثر چند دقیقه دوام دارد؛ نه
ساعت‌ها). تا آن نمونهٔ دیگر قطع نشود، پی‌نگ‌پانگ ابطالِ کلید ادامه دارد.

**این نسخه سه ابزار اضافه می‌کند:**

1. **`fetch_me_status()`** — تست سشن حالا دلیل شکست را دسته‌بندی می‌کند:
   ``duplicated_in_use`` (۴۰۶: جای دیگر فعال) / ``relogin_required`` /
   ``timeout`` / ``error``. خطای `SessionInUseError` (مشغول در ویس‌کال)
   هم دیگر بلع نمی‌شود و به‌درستی «مشغول» گزارش می‌شود (در ۲.۳.۲ اشتباهاً
   «مرده» حساب می‌شد).
2. **گزارش «سینک مجدد سشن‌ها» دسته‌بندی شد** و حالا بخش جداگانه‌ای دارد:
   «⚠️ N اکانت سشن‌شان از جای دیگری آنلاین است — آن نمونه را پیدا و خاموش
   کنید، یا لاگین مجدد بزنید تا کلید تازه ساخته و نسخهٔ دیگر نابود شود»
   + بخش‌های واقعاً-باطل (relogin) و تایم‌اوت شبکه.
3. **توقف خودکار موج ساخت پس از ۵ پیاپیِ 406 متوالی**
   (`AUTH_KEY_DUPLICATED_SYSTEMIC`): وقتی الگو سیستماتیک است (همه به یک
   خطا می‌میرند)، بقیهٔ موج‌ها زده نمی‌شود تا بقیهٔ اکانت‌های سالم هم در
   آتش ابطال نسوزند؛ در لاگ، علت و راه‌حل دقیق نوشته می‌شود.

**اقدام لازم از سمت شما (عملیاتی):** آن نمونهٔ دیگر را پیدا کنید —
`docker ps -a` (کانتینر روباتِ پروژهٔ قدیمی)، `ps aux | grep main.py`
(پروسس دستی روی هاست)، سرور قدیمی هنوز روشن، یا فروشنده/پنل دیگری که روی
همان سشن‌ها کار می‌کند. سپس روی اکانت‌های آلوده «لاگین مجدد» بزنید: لاگین
تازه کلید جدید می‌سازد و نسخهٔ دیگر را خودکار نابود می‌کند.

</div>

---

## نسخهٔ ۲.۳.۵ — 🔌 پایان چرخهٔ «چندبار از سشن خارج شدن» (AUTH_KEY_DUPLICATED)

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۶/۳۱

**علائم:** سیلان `406 AUTH_KEY_DUPLICATED` برای ده‌ها اکانت هم‌زمان، سپس
خارج‌شدن پیاپی اکانت‌ها از سشن، و در نهایت این‌که «اکانت‌ها وارد ویس‌کال
نمی‌شدند».

**مکانیزم خرابی:** کلید سشن هم‌زمان در دو اتصال فعال استفاده می‌شد (مثلاً
اتصال‌های نیمه‌بازِ پروسس/کانتینر قبلی + اتصال‌های تازهٔ resume بعد از
ری‌استارت/کرش، به‌خصوص وقتی ده‌ها کلاینت در یک ثانیه ساخته می‌شدند) →
تلگرام کلید را **برای همیشه** باطل می‌کرد → چون 406 در هیچ‌کدام از لیست‌های
«مرگبار» نبود، سیستم دوباره و دوباره همان کلید مرده را retry می‌کرد
(پدیدهٔ «چند‌بار خارج شدن») → در عمل کل پول اکانت خالی و join ناممکن می‌شد.

**فیکس‌ها (دفاع چندلایه):**

1. **406 مرگبار اعلام شد، همه‌جا:** در مسیر ساخت/warmup کلاینت ویس
   (`_mark_session_dead` جدید)، در `start_call`، در هر دو لیست مرگبارِ
   order_executor، در طبقه‌بندی `join_brain` و در تشخیص مردهٔ
   `health_checker` — اکانت یک‌بار `inactive/dead` علامت می‌خورد و retry
   می‌ایستد.
2. **ساخت کلاینت‌ها pacing گرفت:** سقف همزمانی `CLIENT_CREATE_CONCURRENCY`
   از ۸ به **۲** کاهش یافت (قابل تنظیم از env) و بعد از هر `client.start()`
   مکث تصادفی ۰٫۸–۲ ثانیه گذاشته شد تا resume بعد از ری‌استارت دیگر به
   الگوی سیلابی تبدیل نشود.
3. **لیک رزروی سشن دیگر ممکن نیست (علت «وارد ویس‌کال نشدن»):** رزروهای
   ad-hoc حالا **TTL دارند** (`SESSION_ADHOC_TTL_SEC`، پیش‌فرض ۵ دقیقه) و
   چیزی که وسط راه لغو شده باشد (مثل wait_for) خودبه‌خود منقضی می‌شود؛
   `acquire_voice` هم دیگر بی‌نهایت صبر نمی‌کند (`VOICE_ACQUIRE_WAIT_SEC`،
   پیش‌فرض ۹۰ ثانیه) بلکه خطای کنترل‌شده می‌دهد.
4. **`fetch_me` مقاوم به لغو شد** (همان متدی که «سینک مجدد سشن‌ها» استفاده
   می‌کند): اتصال سبکِ `connect` صریح + قطعِ `shield`شده + آزادسازی رزرو در
   `finally` — دیگر نه زامبی‌اتصال داریم نه اکانتِ گیرکرده «مشغول».
5. **رفع دابل‌استارت دیسپچر** در `check_spambot` (`async with` خودش start
   می‌کند؛ فراخوانی دوم حذف شد).

**نکتهٔ بهره‌برداری:** اکانت‌هایی که کلیدشان با 406 باطل شده، واقعاً سوخته‌اند
و باید در پنل حذف و دوباره لاگین شوند؛ دکمهٔ «🔄 سینک مجدد سشن‌ها» فقط
سشن‌هایی را برمی‌گرداند که هنوز معتبرند.

</div>

---

## نسخهٔ ۲.۳.۴ — ✅ فیکس قطعی دکمهٔ لغو: «در PTB>=v20 هر گروه فقط یک هندلر»

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۶/۳۰

**علامت:** حتی روی ۲.۳.۳ دکمهٔ «🛑 لغو سفارش» هیچ واکنشی نداشت.

**ریشهٔ واقعی و نهایی (اثبات‌شده با خودِ کتابخانهٔ نصب‌شده روی سرور،
python-telegram-bot 22.8):** در PTB نسخهٔ 20 به بعد معنای `block` عوض شده؛
در کد `Application.process_update` بعد از اجرای اولین هندلرِ مچ‌شده در هر
گروه، `break  # Only a max of 1 handler per group is handled` اجرا
می‌شود — یعنی در هر گروه **دقیقاً یک هندلر** اجرا می‌شود و `block=False`
فقط کالبک را به‌صورت تسک هم‌زمان زمان‌بندی می‌کند، نه اینکه آپدیت را به
هندلر بعدیِ همان گروه بسپارد. پس:

- نسخهٔ ۲.۳.۲ (جابه‌جایی ترتیب در group=-1): بی‌اثر بود چون گارد ضداسپم —
  `TypeHandler(Update)` که با **هر** آپدیتی مچ می‌شود — اولِ همان گروه بود
  و همیشه تنها اجراشونده می‌شد.
- نسخهٔ ۲.۳.۳ (`block=False`): بر پایهٔ برداشت اشتباه از معنای `block`
  بنا شده بود و در عمل هیچ تغییری ایجاد نکرد (با شبیه‌ساز واقعی کتابخانه
  اثبات شد خروجی آن `[]` است — هندلر لغو هرگز اجرا نمی‌شود).

**فیکس ۲.۳.۴ — هر مرحلهٔ سراسری، گروه مستقل:**

| گروه | مرحله |
|---|---|
| `-4` | هندلر `cancel_order_<id>` — **اولین چیزی که اصلاً پردازش می‌شود**؛ در همهٔ حالت‌ها (حتی کاربر میوت‌شده/حالت تعمیرات) جواب می‌دهد چون لغو سفارشِ خودِ کاربر امن و idempotent است |
| `-3` | گارد ضداسپم (`TypeHandler`) — تنها هندلر گروهش؛ میوت با `ApplicationHandlerStop` awaited اعمال می‌شود |
| `-2` | نگهبان تعمیرات (۳ الگوی متقابلاً انحصاری) |
| `-1` | پیش‌روتر منوها |

اثبات با همان نسخهٔ 22.8: چیدمان جدید خروجی
`['CANCEL_FIRED', 'guard']` می‌دهد و حتی برای کاربر میوت‌شده
`['CANCEL_FIRED', 'guard_raise']` — لغو همیشه اجرا می‌شود.

**به‌علاوه:**
- لاگ «cancel_order_callback fired: user=… order_id=…» برای اثبات اجرای
  هندلر در لاگ سرور (INFO).
- ثبت تکراری هندلر لغو حذف شد (خطر اجرای دوباره/پیام دوم).
- تست‌های رگرسیون سطح-سورس اضافه شد تا این الگوی شکسته هرگز برنگردد
  (📄 `tests/test_anti_spam.py::HandlerGroupRoutingTests`).

</div>

---

## نسخهٔ ۲.۳.۳ — 🔧 ریشه‌یابی نهایی دکمهٔ لغو: کل group=-1 بلعیده می‌شد

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۶/۳۰

**علامت:** حتی پس از دیپلوی ۲.۳.۲، دکمهٔ «🛑 لغو سفارش» زیر پیام موفقیت
سفارش هیچ واکنشی نداشت.

**ریشهٔ واقعی (عمیق‌تر از حدسی ایموجی پریمیوم — که سالم بود و فقط هشدار
زیباشناختی می‌داد):** `_spam_guard` به‌صورت `TypeHandler(Update)` در همان
گروه `-1` ثبت شده بود و **با هر آپدیتی مچ می‌شد**؛ چون `block` پیش‌فرض
(=True) داشت، پردازش گروه `-1` همیشه همین‌جا تمام می‌شد و هیچ هندلر بعدی
آن گروه — از جمله هندلر سراسری `cancel_order_<id>`، نگهبان تعمیرات و حتی
«پیش‌روتر منوها» — هرگز اجرا نمی‌شد. به همین دلیل جابه‌جایی ترتیب ثبت در
۲.۳.۲ اثری نداشت: هندلر لغو هرگز به نوبت نمی‌رسید.

**فیکس:**
- `TypeHandler(Update, _spam_guard, block=False)` و هر سه ثبت
  `_maintenance_guard` با `block=False` — گاردها فقط «عبوری»‌اند و آپدیت را
  به هندلرهای بعدی گروه می‌سپارند.
- مسدودسازیِ واقعی دست نخورده می‌ماند: کاربر میوت‌شده در اسپم‌گارد و کاربر
  غیرسوپر در حالت تعمیرات همچنان با `raise ApplicationHandlerStop` سخت
  متوقف می‌شوند.
- اثر جانبی مثبت: «پیش‌روتر منوها» (رفع ریشه‌ای «دکمه‌ها جواب نمی‌دهند»)
  که صامت مرده بود، حالا واقعاً فعال است.
- لاگ دیباگ «cancel pressed» از هندلر لغو حذف شد.

</div>

---

## نسخهٔ ۲.۳.۲ — 🔧 فیکس دکمه لغو سفارش + «سینک مجدد اکانت‌های سوخته»

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۶/۳۰

### ۱) دکمه «لغو سفارش» کاربر دوباره پاسخ می‌دهد ❌
**باگ:** نگهبان «حالت تعمیرات» یک `CallbackQueryHandler` بدون فیلتر در
گروه `-1` بود و اولِ ثبت می‌شد؛ چون PTB در هر گروه فقط *اولین* هندلرِ
تطبیق‌یافته را اجرا می‌کند، هندلر سراسری `cancel_order_<id>` که بعد از آن
ثبت شده بود هرگز اجرا نمی‌شد و دکمهٔ «❌ لغو سفارش» در «📦 سفارشات من» /
روی پیام نتیجهٔ خرید کاملاً **بی‌پاسخ** بود.

**فیکس:** ترتیب ثبت جا‌به‌جا شد — هندلر لغو حالا **قبل** از نگهبان تعمیرات
ثبت می‌شود، پس همیشه و آنی پاسخ می‌دهد (لغو زمان‌بندی‌ = عودت کامل،
لغو در-حال-اجرا = محاسبهٔ مصرف-ثانیه‌ای و عودت مانده). لاگ دیباگِ موقتِ
نگهبان هم پاک شد.

### ۲) «🔄 سینک مجدد سشن‌ها» — بازگردانی اکانت‌های ظاهراً سوخته 🔌
**مشکل:** اکانت‌هایی که سشنشان سالم است اما به‌خاطر نوسانِ شبکه/WARP،
رقابتِ موقتِ AUTH_KEY_DUPLICATED هنگام ری‌استارت کانتینر، یا خطای گذرای
تلگرام غلط طبقه‌بندی «inactive» شده بودند، دیگر وارد پول سفارش نمی‌شدند
(نمونهٔ گزارش‌شده: `Requested=50, Eligible=9`) و تنها کنترل، حذف‌شان بود.

**راه‌حل («🚑 گزارش سلامت اکانت‌ها» → دکمهٔ جدید):**
- «🔄 **سینک مجدد سشن‌ها (بازگردانی خودکار)**» روی گزارش سلامت و لیست
  سوخته‌ها: برای هر اکانت غیرفعال یک اتصال سبکِ واقعی (start‌+get_me) می‌زند؛
  اگر سشن جواب بدهد، وضعیت بلافاصله به `active` برمی‌گردد و پرچم اسپمی
  `dead` پاک می‌شود — اکانت دیگر از همان لحظه در پول سفارش‌ها فعال‌اند.
- اکانتِ مشغولِ ویس‌کال (SessionInUse) بی‌خطر رد می‌شود (بدون خطرِ
  AUTH_KEY_DUPLICATED دوباره) و دست‌نخورده می‌ماند؛ سشن واقعاً مرده
  (SESSION_REVOKED/AUTH_KEY_INVALID) در همان وضعیت می‌ماند تا سشن دوباره ساخته شود.
- گزارش پایانی: چه تعداد بازگردانده شد، چه تعداد هنوز مرده، چه تعداد در کال.

### ۳) تمیزکاری‌های موازی
- پترن‌های مردهی ظرفیت (`cap_retry` / `cap_slot_*`) از main.py پاک شدند —
  به تبعِ حذف کامل گارد ظرفیت در ۲.۳.۱.
- `BOT_VERSION = "2.3.2"`.

</div>

---

## نسخهٔ ۲.۳.۱ — 🧹 حذف کامل گارد ظرفیت + رندر صحیح متغیرهای متن استارت

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۶/۲۹

### ۱) حذف کامل گارد ظرفیت از پروژه 🧹
به درخواست مشتری، «اوج مصرف / تکمیل ظرفیت / پیشنهاد ساعت آزاد» از **تمام**
پروژه برداشته شد — نه در پیام کاربر، نه در منطق پذیرش سفارش:

- پیش‌نمایش ظرفیت از کادر «🧾 تایید نهایی سفارش» حذف شد — متن دوباره دقیقاً
  مثل قبل است: سرویس، تعداد، لینک، زمان اجرا، مبلغ، سؤال تأیید.
- پرداخت نهایی (`confirm_order_pay`) دیگر هیچ چک ظرفیتی ندارد؛ سفارش مستقیم
  به بررسی تداخل زمانی + اعتبار کیف‌پول می‌رود (رفتار نسخه‌های قبل از ۲.۲.۲).
- callbackهای `cap_retry` / `cap_slot_*` (رزرو ساعت پیشنهادی/بررسی مجدد)
  کاملاً حذف شدند.
- `services/capacity_planner.py` و `tests/test_capacity_planner.py` حذف شدند؛
  `DatabaseManager.get_capacity_reservations` هم پاک شد.
- سکشن `CAPACITY_*` از `.env.example` حذف شد.

> ✅ «قفل لینک هوشمند» (جلوگیری از تداخل زمانیِ دو سفارش روی **یک لینک**)
> دست‌نخورده باقی مانده — آن مکانیک درونیِ سفارش است و ربطی به محدودیت
> تعداد اکانت ندارد.

### ۲) رندر صحیح متغیرهای متن استارت ✅

**باگ:** رندر متن استارت فقط `{name}` `{id}` `{username}` `{credit}` را می‌شناخت؛
متن سفارشی ادمین که `{brand}` `{tagline}` `{intro}` `{services}` `{benefits}`
`{guide}` `{support}` `{support_hours}` `{cta}` داشت، **خام** نمایش داده می‌شد.

**فیکس (`handlers/general_handlers.py`):**
- رندر دیگر با `str.format` نیست (جایگذاریِ REPLACE دستی) تا هیچ متغیر
  ناشناخته‌ای رندر را نشکند و هیچ placeholder خامی در پیام کاربر دیده نشود.
- همهٔ متغیرها پیش‌فرض فارسیِ معنادار گرفتند: `{brand}` (نام نمایندگی یا
  bot_username@)، `{tagline}`، `{intro}`، `{services}`، `{benefits}`،
  `{guide}`، `{support}`، `{support_hours}`، `{cta}` + `{first_name}`
  و `{user_id}` علاوه بر متغیرهای قبلی.
- هر متغیر با کلید `start_<var>` در bot_settings قابل بازنویسی است
  (بدون ری‌استارت).
- `BOT_VERSION = "2.3.1"`.

</div>

---

## نسخهٔ ۲.۳.۰ — 🛡 حالت ضد اسپم: خروج یک‌هفته‌ایِ دونه‌به‌دونه + کول‌داون لغو

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۶/۲۹

### ۱) حالت «ضد اسپم و محافظت از اکانت‌ها» (پنل جدید سوپرادمین) 🛡

**مشکل:** الگوهای ماشینی ربات (burst ورود/خروج غیرانسانیِ ده‌ها اکانت هم‌IP،
رناتِ بی‌استراحت، آهنگ کاملاً پریودیک) اصلی‌ترین دلیل حذف/محدود شدن اکانت‌ها
توسط آنتی‌اسپم تلگرام بودند.

**راه‌حل (`services/anti_spam.py`):** تنظیمات در دیتابیس ذخیره و از منوی
«🛡 ضد اسپم و محافظت» در تنظیمات سیستم **بدون ری‌استارت** اعمال می‌شوند
(env فقط fallback اولیه است):

- **تاگل کلی ضد اسپم:** وقتی فعال است، موج join با فاصلهٔ ۳–۸ ثانیه + jitter
  انسانی و سقف موج محافظه‌کار (پیش‌فرض ۲) شلیک می‌شود و خروج از ویس‌کال هم
  پراکنده‌تر (۱.۵–۴ ثانیه + jitter) است. وقتی خاموش است، دقیقاً رفتار قبلی
  (مقادیر `VOICE_*` فعلی) حفظ می‌شود — صفر-breaking-change.
- **استراحت اکانت بین سفارش‌ها (😴):** اکانتی که کارش را تازه تمام کرده تا
  X دقیقه (پیش‌فرض خاموش) برای سفارش بعدی انتخاب نمی‌شود؛ تایمر هر اکانت با
  ±۲۰٪ jitter روی `data/account_rest.json` پایدار می‌شود (ری‌استارت-اثبات) و
  در انتخاب کاندید/زمان‌بندی موج/ردیابی خطا و refill لحاظ می‌گردد؛ اگر همهٔ
  پول در استراحت باشد، موتور موج تا نزدیک‌ترین پایان استراحت صبر کرده و مجدد
  اسکن می‌کند (با سقف، نه بی‌نهایت).
- همهٔ مسیرها fail-open هستند: خطای دیتابیس/کش هیچ‌وقت join یا leave را
  بلاک نمی‌کند.

### ۲) خروج گروه/کانال دیگر فوری و یک‌جا نیست — یک هفته بعد، دونه‌به‌دونه 🚪

**مشکل:** در لحظهٔ لغو/پایان سفارش، همهٔ اکانت‌ها فوراً و با هم از گروه خارج
می‌شدند (سیگنال کتابی ربات)؛ اگر مشتری دوباره برای همان گروه سفارش می‌زد،
چرخهٔ مضر leave → rejoin ریسک را دوچندان می‌کرد.

**رفتار جدید (`services/group_leave_scheduler.py` + جدول `pending_group_leaves`):**
- در لحظهٔ پایان/لغو سفارش اکانت **فقط از ویس‌کال** خارج می‌شود (paced، مثل قبل)؛
  خروج از خودِ گروه/کانال برای **هر اکانت** جداگانه زمان‌بندی می‌شود:
  پیش‌فرض **۱۶۸ ساعت (یک هفته)** بعد + فاصله‌گذاری صفی (هر اکانت،
  «شمارهٔ نفر در صف همان گروه × فاصلهٔ خروج») → اجرای نهایی دقیقاً
  **به‌ترتیب** و **دونه‌به‌دونه** (پیش‌فرض هر ۶۰ ثانیه یک اکانت)، هرگز انبوه.
- جاب sweeper هر ۶۰ ثانیه سررسیدها را با claim اتمیک (pending→processing)
  اجرا می‌کند؛ با چند ربات/پروسه هم دوباره‌کاری رخ نمی‌دهد.
- **سفارش مجدد همان گروه** → خروج‌های در صفِ آن مقصد خودبه‌خود لغو و اکانت‌ها
  عضو باقی می‌مانند (تطبیق روی نام کاربری/هش دعوت، نه چک‌باکس لینک خام). اگر
  خودِ اکانت هم به همان چت برگردد، خروج در صفِ او لغو می‌شود.
- FloodWait دقیقاً محترم است (رکورد به بعد از پایان مهلت + سکوت موکول می‌شود)،
  اکانت سوخته/حذفی بی‌صدا جمع می‌شود، خطای موقت تا ۴ بار بک‌آف (۵/۱۰/۲۰/۴۰
  دقیقه) ری‌ترای و سپس «failed» ثبت می‌شود؛ خطای «عضو نیست/چت نیست» = done.
- اگر قابلیت خاموش باشد یا زمان‌بندی به هر دلیلی شکست بخورد، مسیر قبلی
  (خروج فوریِ paced) اجرا می‌شود — هیچ اکانتی هرگز در گروه «گیر» نمی‌کند.
- برای مسیر گروه/کانال، آی‌دی عددیِ چت join‌شده همان لحظهٔ ورود ثبت می‌شود تا
  خروج به‌تأخیرافتاده با آی‌دی دقیق انجام شود، نه حدس لینک.

### ۳) کول‌داون لغو: ۲۰ دقیقه ممنوعیتِ سفارش جدید ⏳ (قابل تنظیم از پنل)

- کاربری که سفارشش را لغو می‌کند، تا X دقیقه (پیش‌فرض **۲۰ دقیقه**؛ از پنل
  سوپرادمین قابل تغییر/خاموش با ۰) نمی‌تواند سفارش جدید ثبت کند.
- ددلاین روی ستون جدید `users.cancel_cooldown_until` ذخیره می‌شود (پایدار بعد
  از ری‌استارت)، و **دو جا** چک می‌شود: شروع «🛍 خرید سرویس» و دقیقهٔ
  پرداخت نهایی — تا بای‌پسِ فلو ممکن نباشد. پیام فارسیِ محترمانهٔ باقی‌مانده
  هم به کاربر نمایش داده می‌شود.

### ۴) متفرقه
- `BOT_VERSION = "2.3.0"` و همگام‌سازی نسخه در تست‌های رگرسیون.
- `tests/test_anti_spam.py`: ۱۵ تست جدید (پروفایل و pacing فعال/غیرفعال،
  پایداری فایل استراحت اکانت، jitter استراحت، نام‌کاربری canonical لینک،
  گاردهای سیم‌بندی هوک‌ها در executor/VCM/handler/admin/main).
- `.env.example` با کل درجه‌های جدید و توضیح فارسی به‌روزرسانی شد.
- پنل «🛡 ضد اسپم و محافظت» (فقط سوپرادمین): تاگل‌ها، تنظیم تأخیر خروج (ساعت)،
  فاصلهٔ خروج دونه‌به‌دونه (ثانیه)، کول‌داون لغو (دقیقه)، استراحت اکانت
  (دقیقه)، مشاهدهٔ تعداد خروج‌های در صف و «🧹 لغو کل صف».
- کلیدهای وضعیت جدید: `AWAITING_ANTISPAM_VALUE = 230` در کنفسیگ مکالمات.

</div>

---

## نسخهٔ ۲.۲.۳ — 🧰 فیکس منوها: تعمیرات سراسری، آمار کامل، لغو از پنل ادمین

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۶/۲۷

### ۱) حالت تعمیرات حالا واقعاً همهٔ ربات‌ها را می‌بندد 🌍
- **باگ:** تاگل تعمیرات فقط `bot_data` همان اپی را که ادمین از طریق آن تاگل
  می‌کرد به‌روز می‌کرد؛ ربات‌های نمایندگی (اپ‌های جدا) پرچم قدیمی (خاموش)
  داشتند و کاربرانشان می‌توانستند سفارش بزنند.
- **فیکس:** تنظیم مرجع در `bot_id=1` ذخیره و پرچم همهٔ اپ‌های فعال همان لحظه
  فلیپ می‌شود؛ `bot_manager` هم در استارتاپ هر ربات، پرچم سراسری را می‌خواند.
  یعنی یک کلید = توقف همهٔ ربات‌ها + پایدار بعد از ری‌استارت.

### ۲) سفارش تازهٔ ثبت‌شده در آمار دیده نمی‌شد 📊
- **باگ:** `get_all_order_stats` فقط `running` و `scheduled` را می‌شمرد؛
  سفارش تازه در وضعیت `pending` (صف) بود و در هیچ آماری ظاهر نمی‌شد.
- **فیکس:** آمار حالا «⏳ در صف اجرا»، «📥 امروز» و «✅ تکمیل‌شده» را هم
  نشان می‌دهد (هم «📉 آمار کل ربات» و هم «📊 گزارش کلی»)؛ حذف پیام
  «در حال جمع‌آوری» هم ضدخطا شد (قبلاً خطای delete کل نمایش آمار را می‌خواباند).
- تاریخچهٔ کاربر هم وضعیت `pending` را درست نمایش می‌دهد («⏳ در صف»).

### ۳) لغو سفارش مستقیماً از لیست‌های ادمین 🛑
- **باگ:** در لیست سفارشات ادمین هیچ دکمه‌ای برای انتخاب و لغو هر سفارش
  نبود؛ تنها راه، فلو غیرشهودی «شمارهٔ ردیف بفرست» بود.
- **فیکس:** زیر «📦 سفارشات اخیر/زمان‌بندی‌شده» و «سفارشات کاربر» در پروفایل،
  برای هر سفارشِ قابل‌لغو دکمهٔ «🛑 لغو سفارش #id» اضافه شد → پیش‌نمایش مالی
  (کل/مصرف‌شده/قابل‌عودت) → لغو با عودت / بدون عودت / انصراف.
- سفارش‌های `pending` هم به فهرست «فعال» لیست‌های ادمین اضافه شدند تا
  قابل انتخاب و لغو باشند.

</div>

---

## نسخهٔ ۲.۲.۲ — 🛡 گارد ظرفیت منابع + بازگردانی گزارش مالی ادمین‌ها

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۶/۲۷

### ۱) گارد ظرفیت منابع قبل از ثبت سفارش (آنی و زمان‌بندی‌شده)

**مشکل:** اگر در یک بازهٔ زمانی، مجموع سفارش‌های فعال/رزروی از ظرفیت اکانت‌های
سالم عبور می‌کرد، اجرا دچار کمبود منبع می‌شد (join ناموفق، سقوط live و در
بدترین حالت لغو زنجیره‌ای سفارش‌ها) و کاربر تا لحظهٔ اجرا بی‌خبر بود.

**راه‌حل (`services/capacity_planner.py`):**
- قبل از پذیرش هر سفارش، مصرف منابع در **کل بازهٔ اجرا** `[شروع، شروع+مدت]`
  سنجیده می‌شود — نه فقط لحظهٔ شروع. پس اگر ساعت ۱۲:۰۰ شلوغ باشد و کاربر
  ۱۲:۱۰ تلاش کند، سفارشش پذیرفته **نمی‌شود**؛ سیستم اولین شروعی را که
  «کل مدت سفارش» در آن جا می‌شود دقیق محاسبه و پیشنهاد می‌کند (مثلاً ۱۳:۳۵).
- پیشنهاد با یک دکمه «📅 رزرو در ساعت پیشنهادی» قابل ثبت است + دکمه
  «🔄 بررسی مجدد ظرفیت».
- پیش‌نمایش زندهٔ ظرفیت در صفحهٔ تأیید سفارش (🟢 موجود / 🔴 تکمیل) قبل از پرداخت.
- محاسبهٔ اوج مصرف به‌صورت event-based و دقیق (نه نمونه‌گیری زمانی)؛
  سفارش‌های «تکمیل و خروج» (بدون مدت) با تخمین امن لحاظ می‌شوند.
- حاشیهٔ ایمن پیش‌فرض ۱۰٪ از پول اکانت‌ها (`CAPACITY_SAFETY_BUFFER_PERCENT`)
  و سقف سفارش همزمان (`MAX_CONCURRENT_ORDERS`) هم اعمال می‌شود.
- **Fail-open:** هر خطای داخلی گارد، مسیر خرید را نمی‌بندد (فقط لاگ).
- ۲۱ تست آفلاین جدید (`tests/test_capacity_planner.py`).

### ۲) بازگردانی گزارش افزایش/کاهش موجودی ادمین‌ها در کانال گزارشات پرداختی

**مشکل:** شارژ/کسر موجودی کاربران توسط ادمین‌ها فقط به ادمین و کاربر اطلاع
داده می‌شد و هیچ ردپایی در «کانال گزارشات پرداختی» (`log_channel_payments`)
نمی‌ماند.

**راه‌حل (`services/payment_reporter.py`):**
- هر تغییر موجودی توسط ادمین، گزارش شکیل (مبلغ، کاربر، ادمین عامل، موجودی
  جدید، ربات، توضیح و زمان شمسی) به همان کانالی می‌رود که رسیدهای پرداخت
  آنلاین می‌روند — همهٔ جریان مالی در یک‌جا.
- ارسال با Markdown + fallback متن ساده؛ هرگز عملیات مالی ادمین را نمی‌شکند.
- تست‌های آفلاین (`tests/test_payment_reporter.py`).

### متفرقه
- `BOT_VERSION` به `2.2.2` بروزرسانی شد (برچسب قدیمیِ جا ماندهٔ 2.2.1).
- متغیرهای محیطی جدید در `.env.example` مستند شدند.

</div>

---

## نسخهٔ ۲.۲.۱ — 🚪 خروج مدیریت‌شده از ویس‌کال (ضد burst)

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۶/۲۱

### مشکل
بعد از **پایان** یا **لغو** سفارش، همهٔ اکانت‌ها یک‌جا (هم‌زمان با `asyncio.gather`)
از ویس‌کال و گروه خارج می‌شدند. این burst شبیه رفتار ربات است و می‌تواند
FloodWait / محدودیت اکانت ایجاد کند.

### فیکس
- `VoiceCallManager.stop_all_for_order` و `cleanup_all` با **فاصلهٔ پلکانی**
  (`VOICE_LEAVE_STAGGER_MIN/MAX` پیش‌فرض ۰.۸–۱.۵ ثانیه) و **سقف هم‌زمانی**
  (`VOICE_LEAVE_MAX_CONCURRENCY=2`) اکانت‌ها را خارج می‌کنند.
- مانیتور سفارش **قبل** از leave متوقف می‌شود تا وسط خروج دوباره join نکند.
- `OrderExecutor._eject_all_fast` / `_cleanup_order` همان pacing را برای
  group/channel و leftoverها اعمال می‌کنند (بدون double-leave روی voice).
- ترتیب leave تصادفی می‌شود تا fingerprint ثابت نداشته باشد.
- کلیدهای env جدید در `.env.example` و `config.py`.

</div>

---

## نسخهٔ ۲.۲ — 🎨 UI رنگی + فیکس ایموجی پریمیوم

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۶/۲۱ · **Bot API 9.4**

### 🐛 باگ‌فیکس‌های حیاتی

- **ایموجی پریمیوم بعد از یک خطا برای همیشه خاموش می‌شد:** خطای
  `Can't parse entities: unclosed end tag` (ناشی از برش وسط تگ `<tg-emoji>`
  در پیش‌نمایش بسته) کل چت ادمین را `mark_unsupported` می‌کرد و حتی با
  روشن‌بودن سوئیچ‌ها دیگر ایموجی پریمیوم ارسال نمی‌شد. حالا فقط خطاهای
  واقعیِ «custom emoji مجاز نیست» چت را blacklist می‌کنند؛ خطاهای parse
  با sanitize + fallback درمان می‌شوند و چت سالم می‌ماند.
- **پیش‌نمایش بسته:** پیام‌ها چندتکه (۲۵تایی) و با `safe_html_truncate`
  فرستاده می‌شوند تا تگ وسط برش نخورد و سقف ۱۰۰ entity رعایت شود.
- **کشف از اکانت (MTProto):** پارامتر درست `stickerset` (نه `sticker_set`)
  برای kurigram/Layer جدید — خطای `GetStickerSet unexpected keyword` رفع شد.
- **بازنشانی blacklist در استارت** و دکمهٔ «♻️ بازنشانی چت‌های مسدود» در پنل.

### ✨ قابلیت‌های جدید UI

- **دکمه‌های رنگی Bot API 9.4** روی همهٔ inline/reply:
  سبز (`success`) = تایید/پرداخت/فعال · قرمز (`danger`) = حذف/انصراف/رد ·
  آبی (`primary`) = بازگشت/ادامه/تنظیمات. تشخیص خودکار از متن دکمه
  (`classify_button_style`) + امکان تنظیم دستی.
- **HTML ایمن:** `safe_html_truncate` / `sanitize_html` / `strip_tg_emoji_tags`
  + `blockquote` / `expandable` / `divider` / `section_title` برای UI تمیز.
- **خوش‌آمدگویی HTML مینیمال** با موجودی فرمت‌شده و کیبورد پایدار.
- کلید env جدید: `PREMIUM_EMOJI_COLORED_BUTTONS=true`

</div>

---

## نسخهٔ ۲.۱ — 💎 ایموجی پریمیوم (Custom Emoji)

<div dir="rtl">

**تاریخ:** ۱۴۰۵/۰۶/۲۱ · **مبتنی بر Bot API 9.4 (۹ فوریهٔ ۲۰۲۶)**

از این نسخه، اگر اکانتِ **مالکِ ربات** اشتراک Telegram Premium داشته باشد،
کل خروجی‌های ربات (منوها، متن‌ها، دکمه‌ها، تیکت، بازنشر پیام کاربر) با
ایموجی پریمیوم/انیمیشنی ارسال می‌شود. راهنمای کامل:
[`docs/premium-emoji.fa.md`](docs/premium-emoji.fa.md)

### ✨ قابلیت‌های جدید

- **لایهٔ ایموجی پریمیوم در خروجیِ ربات:** کلاس‌های `PremiumEmojiBot`
  (زیرکلاسِ `ExtBot`) و `PremiumEmojiApplication` در `utils/premium_bot.py`
  همهٔ متدهای `send_message` / `edit_message_text` / `send_photo` /
  `send_video` / `send_document` / `send_animation` / `send_audio` /
  `send_voice` / `send_media_group` را ارتقا می‌دهند. چون در PTB همهٔ
  مسیرهای ارسال (مثل `context.bot`، `message.reply_text`،
  `callback_query.edit_message_text`، `send_safe`) در نهایت به همین متدها
  می‌رسند، **هیچ هندلری نیاز به تغییر نداشت** و همهٔ متن‌های موجود خودکار
  ارتقا می‌یابند.
- **ارتقای هوشمند متن در هر parse_mode:**
  - HTML → تبدیل ایموجی به `<tg-emoji emoji-id="…">` (بدون تگ تودرتو:
    داخل `<code>`/`<pre>`/`<tg-emoji>` موجود و داخل attributeها دست
    نمی‌خورد)
  - بدون parse_mode → افزودن entity از نوع `custom_emoji` با آفست‌های دقیقِ
    UTF-16 (برای متن فارسی هم درست است)
  - Markdown → تبدیل به HTML (`**بولد**` → `<b>بولد</b>`) و سپس ارتقا
  - سقف ۹۰ ایموجی در هر پیام (تلگرام حداکثر ۱۰۰ entity می‌پذیرد)
- **آیکون پریمیوم روی دکمه‌ها:** ایموجی اول/آخرِ متنِ دکمه‌های **inline** و
  **کیبورد اصلی (reply)** به فیلد رسمی `icon_custom_emoji_id` تبدیل و از
  متن حذف می‌شود (آیکون قبل از متن رندر می‌شود؛ بدون این کار دو ایموجی
  دیده می‌شد).
- **لایهٔ بازگردانی برچسب دکمه‌ها:** هر برچسبی که ایموجی‌اش حذف شده در یک
  نگاشت ثبت می‌شود و `PremiumEmojiApplication.process_update` پیش از
  dispatch هر آپدیت، متنِ دریافتی را عیناً به شکل اصلی برمی‌گرداند و آفست
  entityها را هم اصلاح می‌کند. نتیجه: ده‌ها فیلتر دقیق مثل
  `filters.Regex("^🆘 پشتیبانی$")` و همهٔ `ConversationHandler`ها **بدون
  هیچ تغییری** درست کار می‌کنند.
- **بازنشر ایموجی پریمیومِ خودِ کاربر:** در تیکت (پیام کاربر → ادمین و
  پاسخ ادمین → کاربر، شامل کپشن عکس/ویدئو/ویس/فایل) با `text_html` همان
  ایموجی سفارشیِ کاربر منتقل می‌شود. پیام همگانی و پیام خصوصیِ ادمین با
  `copy_message` / `message.copy()` به‌صورت ذاتی همهٔ entityها را حفظ
  می‌کنند.
- **بستهٔ آمادهٔ شناسه‌ها:** ۱۶۳ کلید معنایی (`check`, `cross`, `rocket`,
  `wallet`, `support`, `settings`, `voice`, `clock`, …) + نگاشتِ
  «یونیکد → شناسه» برای **۳۸۱** ایموجی (با و بدون Variation Selector) به
  انضمام صدها معادلِ دستی؛ پوششِ کاملِ ۱۵۳ ایموجی یونیکدِ موجود در متن‌های
  ربات. (`utils/premium_emoji.py`)
- **اعتبارسنجی خودکار در هر استارت:** همهٔ شناسه‌ها با متد رسمی
  `getCustomEmojiStickers` سنجیده می‌شوند (هر ۲۰۰ شناسه یک فراخوانی)؛
  شناسهٔ نامعتبر از مدار خارج شده و ایموجی یونیکد جای آن را می‌گیرد.
- **پنل ادمینِ ایموجی پریمیوم:** `⚙️ تنظیمات سیستم → 💎 ایموجی پریمیوم`
  شامل چهار کلید روشن/خاموش (ذخیره در دیتابیس)، «🧪 پیام تست»، «📋
  پیش‌نمایش بسته»، «🔄 اعتبارسنجی شناسه‌ها»، «🔧 جایگزینی شناسه» و «🛜
  کشف از اکانت (MTProto)» برای خواندن پک‌های ایموجی دلخواه.
  (`handlers/premium_emoji_handlers.py`)
- **سرویس پایدارِ تنظیمات:** کلیدهای تنظیم در دیتابیس ذخیره می‌شوند و بر
  `.env` اولویت دارند. (`services/premium_emoji_service.py`)
- **ابزار خط فرمان:** `python tools/premium_emoji_sync.py --list |
  --validate | --discover PACKS` برای اعتبارسنجی و کشف شناسه‌ها بیرون از
  ربات، با خروجی آماده برای `.env`.
- **fallback خودکار و تفکیک چندرباتیه:** اگر تلگرام payload ارتقایافته را
  نپذیرد (کانال، مالک بدون پریمیوم، شناسهٔ نامعتبر)، بلافاصله همان پیام با
  payload اصلی ارسال می‌شود و آن چت — به‌تفکیک توکن هر ربات — از فهرست
  ارتقا خارج می‌شود تا دوباره تلاش نشود. ربات‌های نمایندگی هم همین لایه را
  دارند. (`services/bot_manager.py`)

### 🐛 رفع اشکال‌های مهم

- **رفع شکستن HTML در تیکت:** متن پیام کاربر، موضوع تیکت و نام‌ها که از
  دیتابیس می‌آمدند بدون escape داخل پیام HTML قرار می‌گرفتند و هر متن
  حاوی `<` یا `&` باعث `Can't parse entities` و از دست رفتن اعلان می‌شد.
  اکنون همهٔ محتوای دیتابیس با `escape_outside_tags` امن می‌شود و تنها
  تگ‌های ساختهٔ خودِ ربات سالم می‌مانند.
- **رفع بریدن وسط تگ در پیش‌نمایش:** بریدن متنِ HTML‌شده در کاراکترِ ثابت
  می‌توانست یک `<tg-emoji>` را نصف کند؛ اکنون برای پیام‌های کوتاه (≤۶۰
  کاراکتر) خودِ ایموجی پریمیومِ کاربر نمایش داده می‌شود و برای پیام‌های
  بلند، پیش‌نمایشِ متنیِ escape‌شده.
- **رفع گم‌شدن ایموجی پریمیوم در پاسخ ادمین:** پاسخ ادمین به کاربر حالا با
  `parse_mode="HTML"` و `message_content_html` فرستاده می‌شود تا ایموجی
  سفارشیِ ادمین (در متن و کپشن عکس/ویدئو/ویس/فایل) به کاربر برسد.

### ⚙️ تغییرات فنی

- **تغییر مسیرِ parse_mode:** پیام‌هایی که قبلاً با `parse_mode=MARKDOWN`
  (پیش‌فرض `send_safe`) ارسال می‌شدند، حالا به HTML تبدیل می‌شوند؛ این
  تبدیل دقیقاً با قواعد Markdown قدیمیِ تلگرام هم‌خوان است
  (`*بولد*`/`**بولد**` → `<b>`، `_ایتالیک_` → `<i>`، `` `code` `` →
  `<code>`، ```` ```pre``` ```` → `<pre>`، `[متن](لینک)` → `<a href>`) و با
  `PREMIUM_EMOJI_MARKDOWN_TO_HTML=false` قابل خاموش کردن است.
- **نسخهٔ ربات:** ثابت `BOT_VERSION = "2.1.0"` در `constants.py` اضافه شد و
  در لاگ استارت و پنل ایموجی پریمیوم نمایش داده می‌شود.
- **کلیدهای `.env` جدید:** `PREMIUM_EMOJI_ENABLED`, `PREMIUM_EMOJI_TEXT`,
  `PREMIUM_EMOJI_BUTTONS`, `PREMIUM_EMOJI_REPLY_BUTTONS`,
  `PREMIUM_EMOJI_TRAILING_ICONS`, `PREMIUM_EMOJI_MARKDOWN_TO_HTML`,
  `PREMIUM_EMOJI_VALIDATE`, `PREMIUM_EMOJI_SKIP_CHANNELS`,
  `PREMIUM_EMOJI_MAX_PER_MESSAGE`, `PREMIUM_EMOJI_OVERRIDES`.
- **۶۱ تست آفلاین جدید** در `tests/test_premium_emoji.py` (بدون هیچ تماس
  شبکه‌ای): بستهٔ شناسه‌ها، آفست UTF-16، ارتقای HTML، تبدیل Markdown،
  ارتقای markup، بازگردانی برچسب، بازنشر محتوای کاربر، کل خط لولهٔ بات
  شامل fallback و سقف entity، و مسیر اعتبارسنجی/کشف نامربوطی ایموجی.
- **کنترلِ «ایموجی نامربوط»:** `getCustomEmojiStickers` فیلد `Sticker.emoji`
  را هم برمی‌گرداند؛ اگر ایموجیِ واقعیِ یک شناسه با ایموجیِ انتظارِ بسته
  نخواند، در لاگ و پنل ادمین گزارش می‌شود و با
  `PREMIUM_EMOJI_STRICT_MATCH=true` خودکار غیرفعال هم می‌شود.
- **پوشش کامل‌تر نگاشت یونیکد:** با اسکن خودکارِ کل مخزن، ۳۰ معادلِ دیگر
  (🔸 🔹 🔻 ⬜️ 🔟 🏁 ♾ 📆 👮‍♂️ 🏳️ 📁 🚦 📜 ⏭ ⚰️ 🔋 🎉 🔘) به نگاشت اضافه شد تا
  همهٔ ایموجی‌های یونیکدِ متن‌های ربات (به‌جز پیکان‌های تایپی، پرچم و
  ری‌اکشن‌های داخل ویس‌کال) ارتقا یابند.

### 🔎 محدودیت‌های تلگرام (طبیعی، نه باگ)

- ایموجی سفارشی در **کانال** مجاز نیست (فقط خصوصی/گروه/سوپرگروه) → کانال‌ها
  خودکار رد می‌شوند.
- `answerCallbackQuery` (toast دکمه‌ها) و `setMyCommands` از entity/HTML
  پشتیبانی نمی‌کنند → ایموجی یونیکد می‌مانند.
- پیش‌نیاز: اشتراک **Telegram Premium** روی اکانتِ سازندهٔ ربات در BotFather.

</div>

---

## نسخهٔ ۲.۰ — چت داخل تماس + پایداری لغو سفارش

<div dir="rtl">

### ✨ قابلیت‌های جدید

- **مرکز چت داخل تماس (In-Call Chat):** مشتری می‌تواند از اکانت‌های فعالِ یک
  سفارش، به‌صورت تک یا گروهی (multi-select)، کامنت یا ری‌اکشن بفرستد. منو
  «قابل استفادهٔ مکرر» است: تا وقتی سفارش فعال است می‌توان بارها پیام/ری‌اکشن
  فرستاد. (`handlers/incall_handlers.py`)
- **ارسال واقعی پیام/ری‌اکشن در ویس‌کال:** با ارتقا به **kurigram** (fork
  نگهداری‌شدهٔ Pyrogram با Layer جدید تلگرام) متد
  `phone.sendGroupCallMessage` واقعاً کار می‌کند.
- **کلید روشن/خاموش برای ادمین:** قابلیت چت داخل تماس از پنل ادمین
  فعال/غیرفعال می‌شود (کلید تنظیم: `service_incall_chat`).
- **انتخاب سفارش هوشمند:** اگر مشتری چند سفارش فعال داشته باشد، ابتدا سفارش
  موردنظر را انتخاب می‌کند.

### 🐛 رفع اشکال‌های مهم

- **رفع خرابیِ کاملِ ورود اکانت‌ها به ویس‌کال:** پس از سوییچ به kurigram،
  یک monkeypatch قدیمی به ثابتِ حذف‌شدهٔ `pyrogram.utils.MIN_CHAT_ID` اشاره
  می‌کرد و باعث می‌شد **هیچ اکانتی** نتواند وارد تماس شود. اکنون این patch
  فقط روی Pyrogram کلاسیک اجرا می‌شود و روی kurigram (که خودش شناسه‌های
  مدرن کانال را پشتیبانی می‌کند) رد می‌شود. (`services/voice_call_manager.py`)
- **رفع burst در ارسال پیام/ری‌اکشن گروهی:** پیش‌تر همهٔ ارسال‌ها در یک لحظه
  شلیک می‌شد (`asyncio.gather`) و باعث FloodWait و دیده‌نشدن پیام می‌شد.
  اکنون ارسال‌ها با فاصلهٔ منظم (~۱ درخواست در ثانیه) و سقف هم‌زمانی محدود
  انجام می‌شوند: نه یک‌دفعه‌ای، نه کند. قابل تنظیم با
  `INCALL_SEND_STAGGER_MIN/MAX` و `INCALL_SEND_MAX_CONCURRENCY`.
- **رفع گزارش لغوِ تکراری/ناقص:** هنگام لغو سفارش، دو گزارش به کانال می‌رفت
  (یکی کامل، یکی ناقص با «—»). اکنون فقط **یک گزارش کامل و درست** ارسال
  می‌شود. (flag یک‌بارمصرفِ سرکوب گزارش در `services/order_executor.py`)
- **رفع `CHANNEL_INVALID` در ارسال چنداکانتی:** `access_hash` کانال برای هر
  اکانت متفاوت است؛ اکنون peer با سشن همان اکانتِ فرستنده resolve می‌شود.
- **رفع `GROUPCALL_INVALID`:** رفرش خودکارِ رفرنسِ کهنهٔ تماس هنگام ارسال.
- **رفع اسپمِ healthcheck پستگرس:** افزودن `-d` به `pg_isready`.

### ⚙️ تغییرات فنی

- **کتابخانهٔ MTProto:** جایگزینی Pyrogram با `kurigram>=2.2.25` (با نام
  `pyrogram` ایمپورت می‌شود؛ drop-in). سشن‌استرینگ‌های قبلی معتبر می‌مانند.
  `py-tgcalls==2.2.5` بدون تغییر کار می‌کند.
- **دکمه‌های بازگشت:** شبکهٔ ایمنیِ سراسری برای دکمهٔ «🔙 بازگشت» تا هیچ دکمه‌ای
  بی‌اثر نماند.

</div>

---

## نسخه‌های پیشین (خلاصه)

<div dir="rtl">

- **پنل اکانت‌ها (glass UI):** بازطراحی فهرست اکانت‌ها و منوهای ویرایش با
  دکمه‌های شیشه‌ای inline، بدون «آیدی را تایپ کنید».
- **پرداخت چنددرگاهی:** پشتیبانی هم‌زمان از **زرین‌پال** و **آقای پرداخت** +
  منوی انتخاب درگاه؛ عبور درخواست‌های درگاه از پروکسیِ بدون WARP.
- **تیکتینگ حرفه‌ای:** بازطراحی کامل سیستم تیکت + بستن خودکار.
- **گزارش‌های مالی دقیق:** تسویهٔ ثانیه‌ای (pro-rated) و انتخاب عودت/عدم‌عودت
  برای ادمین.
- **زیرساخت WARP ایزوله:** کل ترافیک ربات از کانتینر WARP عبور می‌کند تا
  مدیای صوتی (UDP) پایدار بماند، بدون لمس SSH/شبکهٔ هاست.
- **بهینه‌سازی CPU:** ffmpeg تک‌ترد، صدای سکوت مونو ۲۴kHz، لاگ‌های کم‌حجم،
  uvloop.
- **Adaptive Join Brain:** مدیریت هوشمند هم‌زمانی و backoff برای کاهش
  FloodWait هنگام ورود اکانت‌ها.

</div>

---

<div dir="rtl">

راهنمای کامل راه‌اندازی روی سرور جدید:
[`docs/new-server-setup.fa.md`](docs/new-server-setup.fa.md)

</div>
