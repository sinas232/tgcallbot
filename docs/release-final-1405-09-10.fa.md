# نسخهٔ نهایی و دفترچهٔ کامل دستورات (۱۴۰۵/۰۹/۱۰)

**branch:** `arena/09c2b04d-tgcallbot` · **آخرین commit:** `9c05086` · `BOT_VERSION = 2.3.23` (عمداً دست‌نخورده؛ deploy guard نسخه را پین می‌کند و اثباتِ deploy همان خطِ `🔖 running commit` است).

این سند یک چیز را جواب می‌دهد: **»الان چه کار کنم؟«** — برای هر وضعیتی یک دستور، بدون placeholder.

---

## ۱. خلاصهٔ اینکه چه چیزی خراب بود و چه شد

| # | خرابی (واقعی، از لاگ‌های خودتان) | چرا تکرار می‌شد | اصلاح |
|---|---|---|---|
| ۱ | `[VoiceNet] no egress path` — هیچ DCی جواب نمی‌داد | تونل مرده بود، ولی هیچ‌کس نمی‌فهمید *چرا* | `tools/warp_diag.sh`: حکمِ علت‌دار (`WARP_DROPS_TELEGRAM`, `NO_REGISTRATION`, …) + `--repair` که اول پروتکل را WireGuard می‌کند |
| ۲ | `warp=on` ولی تلگرام مرده | WARP روی MASQUE بود؛ TCP را حمل می‌کرد، MTProto را نه | probe که فقط «پاسخِ تلگرام» را قبول می‌کند (نه trace کلادفلر) |
| ۳ | `DC1 443 FAILED: wrong version number` | پورت ۴۴۳ تلگرام TLS نیست، خطای TLS یعنی CONNECT موفق بوده | دستهٔ خطاهای «شاهدِ موفقیت» از «شکست» جدا شد |
| ۴ | ۳۹ اکانت یکی‌یکی می‌سوختند | egress یک خاصیتِ **هاست** است، نه اکانت | `services/egress_guard.py` — موج‌ها پشتِ *مسیر* صبر می‌کنند، نه اکانت |
| ۵ | سفارش `live=0` ساعت‌ها ادامه می‌داد و پول سرویسِ‌نداده گرفته می‌شد | گارد فقط TCP را می‌دید | `dead_for()` ساعتِ media را هم می‌شمارد ⇒ بیلدِ ۰-live با **refund** تمام می‌شود |
| ۶ | `[MediaProbe] … inconclusive` بعد ادامهٔ همان مسیر خراب | هیچ بریکرِ **سراسری** نبود | `services/media_outage.py` — ۲ چت + ۳ اکانت ⇒ توقف سراسری + canary هر ۹۰s |
| ۷ | `join_transport_failed … TimeoutError` برای همه، در حالی که probeها سبز | MTU/تونل/… قابل اندازه‌گیری بود ولی **join واقعی** نه | `tools/media_ab.sh` (A/B با/بدون تونل) + `tools/media_route_direct.sh` (مسیر media از تونل بیرون) |
| ۸ | «با ری‌استارت درست می‌شود» | وضعیتِ native داخل پروسه بعد از ~۲۴h خراب می‌شود | `reset_media_engines()` — همان کار، **بدون ری‌استارت**، خودکار از بریکر |
| ۹ | `OUR accounts inside this call: 0` (درحالی‌که join شده بود) | `telegram_accounts.user_id` = id **مشتری**، نه id تلگرامیِ اکانت | گزارش‌های دروغ حذف شدند؛ تشخیص فقط از زبانِ همان سشن حرف می‌زند |
| ۱۰ | دستورهای من با `<ACC_ID>` کرش می‌کردند | `<` در bash یعنی redirect | همهٔ ابزارها **بدون placeholder**: `--account/--chat` خودکار از DB |
| ۱۱ | دو چت خراب ⇒ دو pause جدا | بریکر per-chat هیچ‌وقت «هاست خراب است» نمی‌گفت | بریکر سراسری + `--force` در supervisor از فایلِ حکمِ ربات |
| ۱۲ | تایمر watchdog `NEXT -` (هرگز اجرا نمی‌شد) | unit ناقص | `tools/install_egress_watchdog.sh` (چکِ `NEXT`) |

---

## ۲. زنجیرهٔ خوددرمانی (این ترتیب، خودکار)

```
join واقعی
   │
   ├─ موفق  → live++ و canary OK  → همه‌چیز صفر
   └─ TimeoutError (transport)
         ├─ per-chat breaker: ۳ اکانتِ همان چت  → مکث همان چت (۲۴۰s → ۹۰۰s)
         ├─ host breaker: ۲ چت + ۳ اکانت        → توقفِ سراسری + [VoiceEngineReset] در جا
         │                                          └─ canary هر ۹۰s مسیر را می‌آزماید
         ├─ gate موج‌ها می‌بندد → بودجهٔ اکانت دست‌نخورده
         ├─ ۹۰۰s بی‌نتیجه → بیلد با refund بسته می‌شود
         └─ سرور: هر ۲ دقیقه egress_supervisor
               rung 1: warp_diag --repair (اول WireGuard، بعد registration/endpoint)
               rung 1b (opt-in): مسیر media از تونل بیرون (EGRESS_MEDIA_ROUTE_APPLY=1)
               rung 2: بازسازیِ tunnel+bot — فقط idle و بعد از چند دور
```

---

## ۳. نصب / فعال‌سازی (یک‌بار)

```bash
cd /opt/tgcallbot
git fetch -q origin arena/09c2b04d-tgcallbot
git show origin/arena/09c2b04d-tgcallbot:tools/voice_health.sh > tools/voice_health.sh
chmod +x tools/voice_health.sh

# کدِ ربات (نیاز به ری‌استارت؛ گیتِ idle جلوی سفارش زنده را می‌گیرد)
bash tools/redeploy_bot.sh --wait 180

# watchdog هر ۲ دقیقه (idempotent)
bash tools/install_egress_watchdog.sh
```

اثباتِ فعال‌شدن:

```bash
docker logs telegram_bot_container 2>&1 | grep -E "🔖 running commit|LoopHeartbeat" | tail -3
docker exec telegram_bot_container python3 -c "import services.media_outage, services.media_diagnostics; print('modules OK')"
systemctl is-active tgcallbot-egress.timer
systemctl list-timers tgcallbot-egress.timer --no-pager | sed -n '2p'    # NEXT نباید "-" باشد
```

---

## ۴. بررسی روزانه (خواندنی، هیچ‌چیز را عوض نمی‌کند)

```bash
bash tools/voice_health.sh
```

خروجی یک صفحه: کانتینرها → heartbeat → egress → media → حکمِ خودِ ربات → تایمر، و در آخر **یک** حکم:

- `VERDICT: HEALTHY` → سالم (برای اثباتِ join: `bash tools/media_ab.sh`)
- `VERDICT: N problem(s) — next: …` → همان دستور را بزن
- `VERDICT: BOT_DOWN` → `docker logs --tail 120 telegram_bot_container`

خودکارش (اجرای همان نردبان):

```bash
bash tools/voice_health.sh --fix
```

---

## ۴٫۵. «چتت یا پروسه‌ات؟» — سه دستور که فرق را می‌گویند

وقتی سفارش `live=0/N` می‌ماند و `media_ab.sh` می‌گوید «هر دو join شد»، یعنی
هابِ هاست سالم است. آن‌وقت فقط دو احتمال مانده و **آزمایشِ قطعی** این است که
همان **چتِ سفارش** را با یک پروسهٔ تازه امتحان کنی.

```bash
bash tools/media_ab.sh --chat -1002320695800
```

(به‌جای آن id، همان `chat=-100…` را بگذار که در خطوط `[MediaTransport]` لاگ
ربات آمده — اسکریپت خودش هم آن را از لاگ درمی‌آورد و در حکمِ «هر دو join شد»
چاپ می‌کند.)

| نتیجه | معنا | کارِ خودکار ربات |
|---|---|---|
| این چت هم join شد | تفاوت **پروسهٔ در حال اجراست** (native state) | `reset_media_engines()` درجا + تلاش مجدد بعد از ۴۵ ثانیه |
| این چت هم timeout داد | **همین چت** join‌شدنی نیست (کال بسته/عوض شده، لینک مرده) | پیام `That is the chat` + توقف و refund |

```bash
docker logs --tail 200 telegram_bot_container 2>&1 | grep -E "MediaTransport|VoiceEngineReset|MediaOutage|That is the chat"
```

---

## ۴٫۶. «deploy کردم» ولی کانتینر ری‌استارت نشده بود — چطور بفهمیم

دو نقص، یک توهم:

1. گاردِ «سفارش زنده» فقط **داخل** پروسهٔ detached اجرا می‌شد؛ اگر رد می‌شد،
   در شلِ اپراتور **هیچ** چاپ نمی‌شد و خروجی `0` بود. (۱ دسامبر ۱۶:۱۱: سفارش
   ۱۵۶۱ زنده بود، deploy رد شد، و اپراتور به‌جای دیدنِ رد، شروع کرد به
   دیباگِ کدی که هرگز نصب نشده بود.)
2. تأیید با `docker logs --tail 300 | grep -m1 "running commit"` انجام شد؛
   آن خط فقط **یک‌بار در استارتاپ** نوشته می‌شود، پس روی کانتینری با ۲۲ ساعت
   آپ‌تایم در `--tail` نیست — و «خروجی خالی» به‌غلط «deploy نشده» خوانده شد.

اصلاح:

* گاردها در **فورگراند** قبل از detach اجرا می‌شوند؛ رد شدن = پیام + `exit 2`.
* `--wait N` حالا **بلاک می‌کند** تا حکم روشن شود و با همان حکم خارج می‌شود:
  `DONE` → ۰، `INCOMPLETE` → ۱، `REFUSED` → ۲، و ۳۰ خط آخر لاگ را چاپ می‌کند.
* `--detach` برای رفتار قدیمی (fire-and-forget).
* `--status` پاسخِ درست را از `StartedAt` + مارکرِ همان بوت می‌دهد.

```bash
bash tools/redeploy_bot.sh --status
```

```bash
cd /opt/tgcallbot && bash tools/redeploy_bot.sh --wait 240
```

اثبات در خروجی: خطِ `started=` (زمانِ استارتِ فعلی) و
`running commit : 🔖 running commit: <sha>` که از **همان بوت** خوانده شده.

---

## ۴٫۷. «دستورت ترمینال را بست» — و جانشینِ امنِ آن

`docker logs -f` **هیچ‌وقت برنمی‌گردد**: تا وقتی کانتینر زنده است، شل را
نگه می‌دارد؛ و به‌محضِ افتادنِ سشنِ SSH (خوابِ لپ‌تاپ، تغییر شبکه، تایم‌اوتِ
سرور) ترمینال با آن می‌رود. این دستور **به ربات کاری ندارد** — `docker logs`
فقط می‌خواند و هیچ کانتینری را stop/restart نمی‌کند.

جانشینِ امن (خودش تمام می‌شود، فیلترشده، بدون `-f`):

```bash
bash tools/watch_voice.sh
```

```bash
bash tools/watch_voice.sh --seconds 300 --since 900
```

```bash
bash tools/watch_voice.sh --chat -1002320695800
```

- خروجی: یک نگاه به گذشته، بعد پنجرهٔ زنده، بعد **حکم** + دستور بعدی.
- هرگز `-f` نمی‌زند؛ پس ترمینال آزاد می‌ماند و قطعِ SSH آن را نمی‌بندد.
- اگر می‌خواهی فقط یک لحظه را ببینی (بدون انتظار): `--seconds 0`.

اثباتِ اینکه ربات در این مدت سالم بوده (بدون `-f`):

```bash
docker inspect -f 'status={{.State.Status}} started={{.State.StartedAt}} restarts={{.RestartCount}}' telegram_bot_container
```

---

## ۵. عیب‌یابی بر اساس علامت (کپیِ خام، بدون تغییر)

### الف) `[VoiceNet] no egress path` / هیچ DC جواب نمی‌دهد

```bash
bash tools/warp_diag.sh            # حکم: TUNNEL_DOWN / WARP_DROPS_TELEGRAM / …
bash tools/warp_diag.sh --repair   # درمان: WireGuard، registration، endpoint
bash tools/egress_supervisor.sh
docker exec telegram_bot_container python3 tools/net_check.py --timeout 3
```

### ب) `join_transport_failed … TimeoutError` (همهٔ اکانت‌ها، چت‌های مختلف)

```bash
bash tools/media_ab.sh
```

| حکم | معنا | کار |
|---|---|---|
| `the tunnel is the cause` | با WARP مرده، بدون WARP سالم | `bash tools/media_route_direct.sh --apply` سپس دوباره `media_ab.sh` |
| `both paths fail identically` | تونل بی‌گناه | `docker logs --tail 100 telegram_bot_container 2>&1 \| grep -E "VoiceEngineReset\|join_transport_failed"` |
| `media path works right now` | پنجرهٔ گذرا بود | سفارش بده؛ اگر `live=0` ماند، لاگِ `live=` را بفرست |

برگرداندن routing: `bash tools/media_route_direct.sh --revert` · وضعیت: `--status` · پیش‌نمایش: بدون فلگ (dry-run).

### ج) سفارش `live=0/N` ولی لاگ می‌گوید `joined successfully`

```bash
docker logs --tail 200 telegram_bot_container 2>&1 | grep -E "joined successfully|durable_live|native_binding|live="
docker exec telegram_bot_container python3 tools/voice_idle_gate.py
docker exec telegram_bot_container python3 tools/prod_join_probe.py --presence-only
```

### د) ربات «مرده» است ولی کانتینر `running` است

```bash
bash tools/bot_liveness_doctor.sh
docker logs --tail 120 telegram_bot_container 2>&1 | grep -E "LoopHeartbeat|LoopWatchdog|LogPipeline"
```

اگر heartbeat نیست: قبل از `main.py` گیر کرده (`wait_for_db.py` با `exit 2`) — `docker logs` خطِ `DB wait failed` را نشان می‌دهد.

### ه) تایمر watchdog

```bash
systemctl status tgcallbot-egress.timer --no-pager
systemctl list-timers tgcallbot-egress.timer --no-pager
tail -n 20 /opt/tgcallbot/logs/egress_supervisor.log
```

`NEXT -` ⇒ هرگز اجرا نمی‌شود: `bash tools/install_egress_watchdog.sh` و دوباره `list-timers`.

---

## ۶. تنظیمات جدید (همه در `.env.example` مستند شده‌اند)

| کلید | پیش‌فرض | کار |
|---|---|---|
| `VOICE_MEDIA_OUTAGE_ENABLED` | `true` | بریکرِ سراسری روشن/خاموش |
| `VOICE_MEDIA_OUTAGE_MIN_CHATS` | `2` | چند چتِ متفاوت لازم است |
| `VOICE_MEDIA_OUTAGE_MIN_ACCOUNTS` | `3` | چند اکانتِ متفاوت لازم است |
| `VOICE_MEDIA_OUTAGE_WINDOW_SECONDS` | `600` | پنجرهٔ شمارش |
| `VOICE_MEDIA_OUTAGE_SECONDS` | `180` | مکثِ اول (با هر بازشدن دوبرابر) |
| `VOICE_MEDIA_OUTAGE_MAX_SECONDS` | `900` | سقفِ مکث |
| `VOICE_MEDIA_OUTAGE_RESET_SECONDS` | `1800` | ریستِ تشدید |
| `VOICE_MEDIA_OUTAGE_CANARY_SECONDS` | `90` | فاصلهٔ canary (اثباتِ برگشت با join واقعی) |
| `EGRESS_UNSERVED_ABORT_SECONDS` | `900` | بیلدِ ۰-live بعد از این با refund بسته می‌شود |
| `EGRESS_MEDIA_ROUTE_APPLY` | `0` | `1` = اجازهٔ rung 1b (routing رسانه از تونل بیرون) |
| `WARP_DIAG_SAFE_MTU` | `1280` | MTU هدف در درمان |

هیچ‌کدام اجباری نیستند؛ نبودشان = پیش‌فرض.

---

## ۷. ابزارها (همه read-only مگر خلافش گفته شود)

| ابزار | چه‌کار می‌کند | تغییر می‌دهد؟ |
|---|---|---|
| `tools/voice_health.sh` | همهٔ لایه‌ها + یک حکم | نه (با `--fix` نردبان را می‌زند) |
| `tools/warp_diag.sh` | حکمِ egress/media با علت | نه (`--repair` ⇒ بله) |
| `tools/media_ab.sh` | join واقعی با/بدون تونل | نه (join و leave) |
| `tools/prod_join_probe.py` | همان مسیر production برای یک اکانت | نه |
| `tools/media_route_direct.sh` | مسیر media از تونل بیرون | فقط با `--apply` |
| `tools/egress_supervisor.sh` | نردبانِ درمانِ egress | بله (`--force`/`--escalate`) |
| `tools/bot_liveness_doctor.sh` | سلامتِ ربات/کانتینر | نه |
| `tools/install_egress_watchdog.sh` | نصبِ تایمر ۲ دقیقه | بله (نصب) |

---

## ۸. برگشت (rollback)

```bash
cd /opt/tgcallbot
bash tools/media_route_direct.sh --revert          # اگر rung 1b اجرا شده بود
git log --oneline -5                               # کامیتِ قبلی را بردار
git show <COMMIT>:services/voice_call_manager.py > services/voice_call_manager.py
bash tools/redeploy_bot.sh --no-reset --wait 180    # بازسازی روی همان کد
systemctl stop tgcallbot-egress.timer              # اگر خواستی watchdog خاموش شود
```

هیچ‌کدام از این تغییرات، schema یا جدول دیتابیس را عوض نمی‌کنند (فقط `data/media_outage.json` و `data/voice_strategy_cache.json` که هر دو فایل‌اند).

---

## ۹. دو قاعدهٔ ثابت (از خودت)

1. `telegram_bot_container` بدون اجازهٔ تو ری‌استارت نمی‌شود.
2. ری‌استارت خودکار روی freeze خاموش است (`LOOP_STALL_RESTART_SECONDS=0`)؛ ریپورت می‌شود، نه عمل.
