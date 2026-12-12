# TableWatch

Camera-based restaurant floor management: live green/red table map with timers, waiter and cleaning alerts,
queue awareness and an end-of-day report. Multi-location from day one, two logins (owner, manager), waiters get alerts by personal link.

## Architecture

```
 AT EACH RESTAURANT                     YOUR SERVER (one)                         APPS
 IP/CCTV cameras ──RTSP──► edge box ──text events only──► FastAPI + DB ──WebSocket──► manager phone / kitchen tablet
 (or phone / video file)   edge/edge.py   (never video)   state machine + alerts ──Web Push──► waiter phones
                           YOLO + ByteTrack                reports                  └──► owner dashboard (all locations)
```

* **Only the edge box uses AI** (person detection + tracking). Everything else - timers, alerts, reports - is plain rules code.
* Data model: `Org → Location → Camera / Table(zone) → Session / Event`. Every query is filtered by location and org.
* Table states: `free → seated → served → dirty → free`. Occupancy comes from the camera. *Served* / *cleaned* come from, in order of
  preference: **dish detection** (optional, below), a POS calling `POST /edge/events` with `{"type":"served"}`, or a staff tap
  (manager app or the waiter's link). The taps always keep working as a fallback.

## Run it now (no camera needed)

```bash
pip install -r requirements.txt
python scripts/seed_demo.py         # demo data; prints the edge keys
./run_server.sh                      # open http://localhost:8000
python scripts/simulate.py --key <Downtown edge key> --speed 30     # fake guests, in another terminal
```
Logins: `owner@demo.com` / `demo12345`, `manager@demo.com` / `demo12345` (Downtown only).
Waiter links: Team tab → copy link → open on a phone (same network: use `http://YOUR-LAPTOP-IP:8000/join.html?t=...`).
Demo alert rules are 30 s so alerts fire quickly; real default is 5 minutes (Settings tab).

Tests: `python -m pytest tests -q`  (80 tests: state machine, reports, API/roles/tenant isolation, zone logic, edge loop, dish automation, security, POS, camera discovery, tuning tools, ops/alerts).

## Automatic served / cleaned (dish detection)

The camera box also counts cups, bowls, bottles, glasses and cutlery inside each table's zone (median over ~10 s, so one missed
detection doesn't matter) and reports the number. With **Settings → Automatic served / cleaned** switched on:

* **Served** - when the party sat down the system recorded the *table setting* (items already on the table: glasses, cutlery).
  Once `auto_served_items` (default 2) more items than that appear, the table becomes *served*. A pre-set table never auto-serves.
* **Cleaned** - after guests leave, once the item count is back to the table setting and has stayed there for `auto_clean_wait_s`
  (default 60 s), the table becomes *free*. Dishes still on the table = it stays *needs cleaning*.
* Safety: nothing happens automatically if the camera box hasn't reported for 2 minutes (stale data), or if the switch is off (default).
* Try it without a camera: switch it on in Settings, then `python scripts/simulate.py --key <key> --dishes`.

The standard model (COCO) knows cup, bowl, bottle, wine glass, fork, knife, spoon but **not plates**. Plates are the dish people
notice most, so for good accuracy fine-tune a model on 100-300 photos of your own tables (labels such as `plate`, `glass`) and run
`edge.py --model your_model.pt` - classes named plate/dish/glass/mug/food are picked up automatically. Use `--no-dishes` to switch dish counting off.

## Using real cameras (box installer + automatic camera discovery)

**On the mini-PC at the restaurant** (Ubuntu/Debian, Python 3.10+, same network as the cameras):

```bash
sudo ./edge/install.sh --api https://app.example.com --key <edge key from Settings>   # add --gpu, --no-ai, --dry-run if needed
```
This installs a systemd service that **starts on boot, restarts itself after a crash, and updates itself** from your server
(every 10 min: sha256-verified download, smoke test, automatic roll back if the new version crash-loops).
Logs: `journalctl -u tablewatch-edge -f`. Remove: `sudo ./edge/uninstall.sh`. Turn self-update off on the server with `TW_EDGE_AUTO_UPDATE=0`.
For a quick trial without installing: `python edge/edge.py --api http://SERVER:8000 --key <key>` (`pip install -r edge/requirements.txt`).

**Adding cameras:** *Cameras & tables → Find cameras.* The box scans the network (ONVIF WS-Discovery), you type the camera's username/password,
it reads the video address from the camera (or tries the common paths per brand), you pick a stream. The password is only ever sent to the box;
the browser never sees it again. You can still type an address by hand (RTSP, `http://phone:8080/video`, a video file path, or `0` for a USB webcam).

Then draw a polygon around each table (include chairs) and one **queue** zone at the door, and arrange the tables on the **Floor map**
(drag and drop; the live floor can show cards or the map).

## Waiter sections and shifts

*Team tab:* tick the sections (the "place" of each table) a waiter covers. A late-service alert goes only to waiters on shift whose
sections include that table; if nobody on shift covers it, **everyone on shift** is alerted (an alert is never lost). Waiters can switch
themselves on/off shift on their own page (break). Waiters with no sections get everything.

## Cash register (POS) hook - the most reliable "served" signal

*Settings → Cash register (POS) connection* shows a webhook URL and a secret. Your POS (or its developer) sends:

```
POST <webhook url>
X-Signature: sha256=<hex HMAC-SHA256 of the raw body, key = secret>
{"event": "served", "table": "12"}        or   {"events": [ {...}, {...} ]}
```
Events: `served` (also food_served, order_delivered...), `cleaned`, `seated` (table/check opened); `paid`, `order_sent` etc. are recorded without changing state.
Set each table's **POS table no.** under *Cameras & tables* (if empty, the table's name is matched). Requests are signature-checked and rate-limited.
Each POS vendor has its own format: a small adapter that converts their webhook to this one is the only per-vendor work.

## Detection tuning (do this at your first real restaurant)

1. **In the app:** *Settings → Detection tuning* (person/item confidence, still-person window and movement). Every **Wrong?** tap on a
   table fixes the status immediately, logs who/when, and makes the box upload one picture (*Activity* tab).
2. **Offline, from a video file** (repeatable, no restaurant needed):
   ```bash
   python edge/tools/analyze.py lunch.mp4 --zones zones.json --save-detections det.jsonl --events-out events.csv --annotate out.mp4
   python edge/tools/evaluate.py --events events.csv --truth truth.csv        # precision / recall / delay per table
   python edge/tools/sweep.py --detections det.jsonl --zones zones.json --truth truth.csv   # tries many timing/filter settings, no re-detection
   ```
   `truth.csv` has one line `time,table,occupied|vacated` (e.g. `95,T01,occupied` or `12:30,T01,vacated`) for each real change you see while watching the video once.
3. **Train on your own tables:** `python scripts/export_training.py` turns the corrected frames into a YOLO dataset; `python scripts/train.py dataset`
   fine-tunes a model (add `plate`, `glass` classes); install it on the box with `--extra "--model /opt/tablewatch-edge/models/mine.pt"`.

## Push notifications to waiters' phones

Works in-page out of the box (sound + vibration while the link is open). For background push, generate keys and restart:
```bash
python scripts/gen_vapid.py          # prints 3 export lines
```
Browsers only allow push on **HTTPS** (or localhost), so put the server behind HTTPS (Caddy/nginx/Cloudflare Tunnel) for phones.

## Accounts and security

* Passwords hashed (PBKDF2); **login rate limiting** per IP and per e-mail; account **locks for 15 min after 8 wrong passwords**.
* **E-mail verification** and **password reset** by one-time, expiring, hashed links (needs SMTP, see below; in development messages are written to `data/outbox/`).
* **Two-factor login (authenticator app + 8 one-time recovery codes)** - recommended for owners (the app shows a reminder until it's on).
  Changing the password or "Sign out on all devices" invalidates every other session.
* **Activity tab (audit log):** who changed what and when (settings, cameras, tables, layout, corrections, sign-ins). Secrets are redacted.
* Security headers on every response (CSP without inline scripts, HSTS over HTTPS, no framing).
* In production the server refuses to start with an unsafe configuration (see `.env.example`).

## Deploying to a server (HTTPS, PostgreSQL, backups, monitoring)

On a fresh Ubuntu server with a domain pointing to it:

```bash
cp .env.example .env      # fill in DOMAIN, DB_PASSWORD, TW_SECRET (openssl rand -hex 32), TW_PUBLIC_URL, SMTP, VAPID keys
sudo ./deploy/deploy.sh   # installs Docker, builds, starts app + PostgreSQL + Caddy (automatic HTTPS), schedules nightly backups
```
* **Migrations:** the container runs `alembic upgrade head` on every start; in production the app refuses to run on an out-of-date schema.
  After changing models: `alembic revision --autogenerate -m "what changed"` and commit the file.
* **Backups:** `scripts/backup.sh` (SQLite online backup or `pg_dump`, keeps 14, optional off-site command `BACKUP_UPLOAD_CMD`); nightly via systemd timer.
  Restore: stop the app, `scripts/restore.sh <file>`. **Test a restore once** before you rely on it; copy backups off the server.
* **Monitoring:** `/healthz` (alive), `/readyz` (database reachable), `/metrics` (Prometheus text; protect with `TW_METRICS_TOKEN`, blocked at the proxy by default).
  If a camera box stops reporting for 3 minutes **during opening hours**, owners get an e-mail (and a Slack/Discord/Teams message if `TW_ALERT_WEBHOOK` is set), and again when it is back.
* One app process only (live timers, WebSocket hub and rate limiter are in-process). That comfortably serves many restaurants; scaling beyond needs Redis for those three.
* Without Docker: `pip install -r requirements.txt "psycopg[binary]"`, set the same variables, `alembic upgrade head`, run `uvicorn` behind your own HTTPS proxy with `TW_TRUSTED_PROXY=1`.

## Roles

| | Manager | Owner |
|---|---|---|
| Live floor, alerts, serve/clean/reset taps | ✓ | ✓ |
| Cameras, table zones, alert rules, waiter links | ✓ | ✓ |
| Reports, Activity (own locations) | view | ✓ |
| Restaurant profile & hours, edge key, add locations, invite managers, multi-location overview | - | ✓ |
| Delete cameras, reset data | - | ✓ |

Waiters are not accounts: personal link + push only.

## Known limits (be honest with customers)

* **Detection is not verified on real footage yet.** Zone/debounce logic, the pipeline, the tuning tools and the dish automation are tested with simulated
  and recorded detections; YOLO+ByteTrack accuracy depends on camera angle and lighting. Run a full-day trial at a real restaurant with the tuning tools above before selling.
* A waiter or guest standing still in a zone for a minute can look like a seated guest. The stationary filter and confirm timers reduce this; **Wrong?** fixes mistakes. Best fix: high-corner views and tight polygons.
* Automatic served/cleaned is a heuristic on dish counts (phones, menus, flowers look like cups; hidden dishes are missed; COCO has no "plate"). It ships **off** - verify, fine-tune, then switch it on. A POS hook is more reliable.
* The queue ETA is a heuristic (oldest seating vs average stay).
* ONVIF discovery and the installer were written to the standards and unit/dry-run tested, but not yet run against real cameras or a fresh Ubuntu box: expect small per-brand fixes.
* In-memory rate limiting is per process. Backups should be copied off the server.
* Cameras + people tracking has legal requirements (signage, retention, consent) that vary by country. Processing on the box and sending no video helps.
* **Billing/subscriptions are not implemented** (deliberately left out for now).
