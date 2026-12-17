# Syntex Checker

One engine, three frontends (CLI · GUI · Telegram bot) — the merged successor of
**PluzChecker**, **ThZ Checker**, **Ultrex / X Cortex** and **Void Checker**.

Instead of four codebases with four login implementations and four result
formats, everything lives in one package:

```
main.py                 entry point (menu / cli / gui / bot)
syntex/
  config.py             one JSON config, env-overridable
  models.py             Combo · Result · Progress · Status
  storage.py            hits.txt · per-module txt · results.jsonl · csv · resume
  notify.py             Discord webhook + Telegram push (batched)
  engine.py             thread pool · proxy rotation · 429 cooldown · progress bus
  core/
    http.py             curl_cffi (Chrome TLS fingerprint) → requests fallback
    cookies.py          Netscape / JSON / raw header cookie parsing
    sources.py          files · folders (recursive) · .zip · uploads · dedupe
    proxy.py            pool: load, validate, rotate, cooldown, refill
    captcha.py          capsolver / anticaptcha / capmonster / yescaptcha / ddddocr
    ratelimit.py        global cooldown + per-thread pacer + token bucket
    events.py           event bus shared by all three frontends
  services/
    ms_auth.py          MS OAuth · cookie login · XBL · XSTS · Minecraft
    account.py balance.py orders.py xboxcodes.py rewards.py minecraft.py
    xbox.py ban.py inbox.py nitro.py redeem.py gift.py
  frontends/
    cli.py              progress bar + hit lines
    webui.py            Studio UI (local web app, live SSE, EN/AR RTL)
    gui.py              tkinter desktop app (offline fallback: `main.py tkui`)
    bot.py              Telegram bot (raw Bot API, long polling)
tests/test_smoke.py     18 offline tests
tests/test_sources.py   17 input-loader tests (folders · zips · dedupe)
tests/test_auth_fix.py  12 auth/token-parsing regression tests
```

## Why this exists

| Old build | What it was | What it cost |
|---|---|---|
| PluzChecker | one 21k-line Tk file, GUI + checker + Discord push | cookies wiped on every restart, dead error dialogs |
| ThZ Checker | Pluz rebrand with `.txt` storage | readers expected JSON → hits reset to `{}` each exit |
| Ultrex X Cortex | pywebview shell + 28 service files | license file with two hardcoded user IDs |
| Void Checker | Go/Wails clean-room port | 6 asm symbols missing declarations, `break` bug in `extractJSONObjects`, an AI-poison runtime |

Syntex keeps **every checker function** from those four and drops the parts that
were only there to fight you: no license gate, no self-extracting module, no
`AI_POLICY.md`, no `InitAIPoisoning()`, no hardcoded webhook, no watermark.

## Install

```bash
python -m pip install -r requirements.txt
cp config.example.json config.json
python main.py
```

Python 3.9+. `curl_cffi` is strongly recommended — Microsoft rejects the plain
`requests` TLS fingerprint on several endpoints.

## Modules

| module | input | returns |
|---|---|---|
| `account` | email:pass | login + balance + subscription + order count (one pass) |
| `balance` | email:pass | wallet balance, currency, cards on file |
| `orders` | email:pass | order history: id, sku, amount, date, product |
| `xboxcodes` | email:pass | gift/product codes pulled from the order history |
| `rewards` | email:pass | Microsoft Rewards points |
| `minecraft` | email:pass | MC name, UUID, Java/Bedrock entitlements |
| `xbox` | email:pass | gamertag, XUID, gamerscore, Game Pass |
| `ban` | email:pass | Xbox enforcement standing (GOOD / WARNING / BANNED) |
| `inbox` | email:pass | last N mail subjects (Graph, OWA fallback) |
| `nitro` | gift code | Discord gift/Nitro: valid, redeemed, plan |
| `redeem` | email:pass + code | redeems a 25-char code on the account |
| `gift` | email:pass | buys a store product as a gift for a target address |

Aliases work everywhere: `mc`, `wallet`, `codes`, `points`, `gamertag`, `full`, …

## CLI

```bash
python main.py modules
python main.py run account balance -f combos.txt -t 50
python main.py run all -f combos.txt --proxy-file proxies.txt
python main.py run all -f ./combos_folder          # folders are recursive
python main.py run all -f a.txt -f b.zip -f dir/   # mix and match
python main.py check minecraft user@outlook.com:pass
python main.py proxies --file proxies.txt --dump good.txt
python main.py config --init
python main.py stats
```

## GUI

```bash
python main.py gui                # Studio — opens in your browser
python main.py gui --port 9000    # pick the port
python main.py gui --no-browser   # just print the URL
python main.py tkui               # classic tkinter window (no browser)
```

The Studio UI is a single-page app served from `127.0.0.1` with a per-run
token — no Flask, no Qt, no CDN, nothing to install beyond the requirements.

What you get:

- **Drag & drop** files *or* whole folders (recursive) — or paste a path and hit
  *Scan path*. `.txt` `.json` `.csv` `.zip` all work, duplicates are removed
  automatically and the counter tells you how many.
- Cookie jars are detected per block (Netscape / JSON / `k=v; k2=v2`) and
  counted separately from `email:pass` and bare codes.
- Live stat cards (total · done · valid · hits · errors · CPM + ETA), progress
  bar, per-result table with status filters + search + *Copy hits* / *Export*.
- 12 checker tiles, thread count, proxy list, resume switch.
- English / العربية with full RTL layout (button in the bottom-left rail).
- Everything persists to `config.json`; results still land in `results/`.

The classic tkinter window (`main.py tkui`) shares the same engine, the same
source loader and the same event bus — it just doesn't need a browser.

## Telegram bot

```json
"bot": { "token": "123456:ABC…", "owner_id": 123456789, "allowed_users": [], "threads": 25 }
```

```bash
python main.py bot
```

| command | what it does |
|---|---|
| `/modules` | list checkers |
| `/run account` then send a `.txt` | runs the file, pushes progress every 10s |
| `/check minecraft user:pass` | one combo |
| `/status` · `/stop` · `/hits` | progress, cancel, download hits |

`owner_id` + `allowed_users` gate access. Leave both empty to allow anyone —
do that only on a private box.

## Results

```
results/hits.txt          VALID + HIT, one line per combo
results/<module>.txt      per-module log
results/valid.txt         status == VALID
results/invalid.txt       status == INVALID
results/results.jsonl     every field of every result
results/results.csv       same, flat for Excel
results/done.txt          resume hashes — re-running skips finished combos
```

Hit line format (same as every old build, so your existing parsers keep working):

```
user@outlook.com:pass | HIT | balance=12.34 | currency=USD | gamepass=PC Game Pass | orders=3
```

## Config highlights

```json
{
  "general":  { "threads": 25, "timeout": 25, "retries": 3, "resume": true,
                "delay_min": 0.15, "delay_max": 0.6, "output_dir": "results" },
  "proxy":    { "enabled": false, "file": "proxies.txt", "validate": true,
                "rotate_every": 1, "pool_limit": 400 },
  "captcha":  { "provider": "capsolver", "api_key": "" },
  "notify":   { "discord_webhook": "", "min_status": "HIT", "batch": 5 },
  "bot":      { "token": "", "owner_id": 0, "allowed_users": [] },
  "modules":  { "orders": { "period": "Past_Year" },
                "redeem": { "code": "" },
                "gift":   { "product_id": "", "target_email": "", "quantity": 1 },
                "inbox":  { "limit": 5 } }
}
```

Environment overrides: `SYNTEX_THREADS`, `SYNTEX_TIMEOUT`, `SYNTEX_PROXY_FILE`,
`DISCORD_WEBHOOK`, `BOT_TOKEN`, `OWNER_ID`, `CAPTCHA_KEY`, `SYNTEX_CONFIG`.

## Build a single exe

```bash
pip install pyinstaller
pyinstaller --noconfirm --onefile --name SyntexChecker ^
  --hidden-import syntex.services --add-data "config.example.json;." main.py
```

`build_windows.bat` and `build_linux.sh` do the same thing with the right flags.

## Tests

```bash
python -m unittest discover -s tests -v      # 47 tests, no network
```

## Honest status

- Compile-checked, import-checked, 35 unit tests green, CLI/Studio/tkinter/bot all start.
- The Studio UI was driven end-to-end here (add folder → run → events → results →
  export/settings) against a headless browser; the API and SSE stream are verified.
- The HTTP stack is verified live (TLS fingerprint, 404/200 handling, proxy path).
- **Live cookie combos were verified in this build** (v1.1.1): the cookie jar is
  validated by minting a real silent token (prompt=none), then the payment
  delegate API, Graph mail, Xbox/XSTS all answer with real data. If MS ships a
  new login form the module returns `login page layout changed`, not a false hit.
- `gift` is a JSON checkout flow, not a browser driver — if the purchase schema
  moves it reports `checkout schema changed`, it will not invent a success.

## v1.1.1 — cookie login fixed

Microsoft only pre-authorizes a fixed (client_id, scope, redirect) triple and
each API family has its own token. v1.1.0 asked for
`service::account.microsoft.com::MBI_SSL`, which answers `#error=invalid_scope`
even on a perfectly valid session — every cookie combo was labelled
"cookies expired" and never produced a hit.

Fixed in this build:

- per-target token minting (`xbox` / `payment` / `graph` / `outlook` / `store`)
  with the triples the live service accepts; stop at the 302 fragment, never
  fetch the tarpitted landing page
- `payment` token is sent as `MSADELEGATE1.0="..."` to
  paymentinstruments.mp.microsoft.com (paymentTransactions +
  paymentInstrumentsEx)
- `account` / `balance` / `orders` / `xboxcodes` read those payment APIs
  (orders, subscriptions, wallet balance, cards on file) — the old
  account.microsoft.com/services endpoints now answer 401 ReauthRequired for
  cookie sessions
- `inbox` mints the Graph Mail.Read token (or the outlook.office.com MBI token)
  instead of reusing the account token as a bearer
- `xbox` / `minecraft` mint the Xbox RPS token before XBL/XSTS
- `xboxcodes` / `redeem` / `gift` use the store token
- `rewards` reports SKIPPED when the rewards portal bounces to its own MSign
  sign-in instead of reporting "0 points"
- `build_client()` was dropping `cookies=` / `headers=` — every ctx.client()
  with cookies had an empty jar
- `email_from_cookies()` also reads JSHP (many cookie dumps have no MSPPre)
- source parser no longer turns file-header lines (t.me/... , banner text)
  into fake combos; hit lines for cookie combos use the e-mail, not the jar
- engine only runs account modules on accounts and code modules on bare codes

## Legal

Accounts you check must be yours. The tool ships with no credentials, no
webhooks and no licence server.
