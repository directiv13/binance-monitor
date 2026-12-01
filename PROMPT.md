# Task: Build a Binance USD-M Futures orders & positions monitor (Telegram + Pushover)

You are a senior Python engineer. Build a production-ready service in the current (empty) repository.
Work step by step, write tests along the way, and finish with a working `docker compose up`.
When this prompt and the current Binance / Telegram / Pushover docs disagree on endpoints, payloads
or event names, check the current official docs and follow them. Keep every base URL configurable.

## 1. What the service does
The service watches one or more Binance **USD-M Futures** accounts in real time and:
1. Posts a message to a **specific topic** (forum thread) of a Telegram group whenever an order is
   **created, updated, or removed**, or a position is **opened or closed**.
2. Keeps **one pinned message** in that topic up to date with **all current open positions and open
   orders** across all accounts.
3. Sends a **Pushover** notification to every subscribed user whenever a position is **opened or closed**.
4. Lets users subscribe or unsubscribe to Pushover through **private chat** with the bot.
5. Lets administrators add Binance accounts at runtime. No restart is needed.

## 2. Tech stack (use these)
- Python **3.12**, fully `asyncio`, type hints everywhere, `ruff` + `mypy` clean.
- Telegram: **aiogram 3.x**.
- HTTP: **httpx** (async). WebSocket: **websockets**.
- Binance: write a **thin in-house client** (HMAC-SHA256 signing, REST + user-data stream).
  Do NOT use ccxt or python-binance.
- Storage: **SQLite** via `aiosqlite`. Keep a small hand-written migration step: a `schema_version`
  table plus numbered SQL migrations applied at startup.
- Config: `pydantic-settings`, read from `.env`.
- Crypto: `cryptography` (Fernet) for API key and secret encryption.
- Tests: `pytest`, `pytest-asyncio`, `respx` (httpx mocking).
- Packaging: `pyproject.toml` (use `uv` or plain pip; pin versions).

## 3. Configuration (`.env`, commit only `.env.example`)
| Variable | Purpose |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Bot token |
| `TELEGRAM_CHAT_ID` | Target group (supergroup with topics), e.g. `-100…` |
| `TELEGRAM_TOPIC_ID` | `message_thread_id` of the topic to post in |
| `ADMIN_IDS` | Comma-separated Telegram user IDs allowed to run admin commands |
| `PUSHOVER_APP_TOKEN` | Pushover application token |
| `ENCRYPTION_KEY` | Fernet key used to encrypt Binance API keys/secrets in SQLite |
| `DB_PATH` | Default `/data/monitor.db` |
| `BINANCE_FAPI_URL` | Default `https://fapi.binance.com` |
| `BINANCE_FSTREAM_URL` | Default `wss://fstream.binance.com` |
| `PINNED_REFRESH_SECONDS` | Periodic pinned-message refresh (mark price / PnL), default `60` |
| `RECONCILE_SECONDS` | Periodic REST reconciliation, default `300` |
| `LOG_LEVEL` | Default `INFO` |

Validate the config at startup and fail fast with a clear message. Document how to generate the
Fernet key in the README.

## 4. Bot commands

### Admin commands (private chat only, sender must be in `ADMIN_IDS`)
- `/add_account <name> <api_key> <secret>`. Also accept the literal text `/add-account …` via a regex
  message handler, because Telegram bot commands cannot contain `-`.
  - **Delete the user's message right away** (it contains secrets), even if validation fails.
  - Check that `name` is unique, using `[A-Za-z0-9_-]{1,32}`.
  - Check the credentials with a signed call (e.g. `GET /fapi/v2/account` or the current
    equivalent). If the call fails, reply with the Binance error and store nothing.
  - Encrypt the key and secret with Fernet, store them, and start monitoring that account right away.
  - Reply with a confirmation that never echoes the key or secret.
- `/accounts`: list the account names, their status (connected / error), and when each was added.
- `/remove_account <name>`: stop that account's monitor and delete its stored data.
- Non-admins who try admin commands get a short "not allowed" reply. Log the attempt.

### User commands (private chat only)
- `/subscribe <user_pushover_key>`: check the key with Pushover `POST /1/users/validate.json`,
  then upsert `(telegram_user_id, pushover_key)` and confirm. Re-subscribing replaces the key.
- `/unsubscribe`: remove the user's subscription and confirm (it is fine if none existed).
- `/start` and `/help`: short usage text.
- In the group, the bot ignores commands; it only posts. If someone tries a private-only command in
  the group, reply "please DM me".

## 5. Binance integration (USD-M Futures)
Run one `AccountMonitor` asyncio task per account, managed by a `MonitorManager` that can
start and stop monitors at runtime.

For each account:
1. **Snapshot on start:** call the signed REST endpoints for open orders (`GET /fapi/v1/openOrders`)
   and positions (`GET /fapi/v2/positionRisk` or the current v3). Also fetch open **conditional/algo
   orders** if the current API keeps them separate (Binance moved STOP/TP/trailing orders to an Algo
   service: check `openAlgoOrders` and the `ALGO_UPDATE` stream event in the current docs, and
   handle them as orders).
2. **User data stream:** get a listenKey with `POST /fapi/v1/listenKey`, connect to the stream,
   send a keepalive (`PUT`) every 30 min, and reconnect before the 24 h limit.
   Handle `listenKeyExpired`. Reconnect with exponential backoff plus jitter.
3. **Events:**
   - `ORDER_TRADE_UPDATE` (and `ALGO_UPDATE` if applicable), mapped to order lifecycle:
     - **new**: execution type `NEW`.
     - **updated**: `AMENDMENT` only (price or qty modified).
     - Partial fills (`TRADE` with status `PARTIALLY_FILLED`) are **not posted**. They update
       `filled_qty` in the DB and the pinned message, and nothing else.
     - **removed**: final status `FILLED`, `CANCELED`, `EXPIRED`, `EXPIRED_IN_MATCH` or `REJECTED`.
       Show the reason (filled / canceled / expired / rejected).
   - `ACCOUNT_UPDATE`: position changes. Compare each `(symbol, positionSide)` with the stored state:
     - `0 → non-zero`: **position opened**.
     - `non-zero → 0`: **position closed**.
     - A sign flip in one-way mode counts as **closed**, then **opened**.
     - Size changes without open or close: update the stored state and the pinned message only.
       Do not post or push.
4. **Reconciliation:** on reconnect and every `RECONCILE_SECONDS`, fetch a fresh REST snapshot and
   compare it with the DB. Post any change missed while disconnected, labelled `(detected on resync)`.
5. **Signing:** HMAC-SHA256 over the query string, `X-MBX-APIKEY` header, `recvWindow=5000`.
   Track the server-time offset (`GET /fapi/v1/time`) and retry once on error `-1021`.
   Respect `429` / `418` and `Retry-After`.
6. One account failing (bad key, IP ban, network) must never affect the others. Mark it as `error`,
   keep retrying with backoff, and post one warning to the topic when it goes down and one when it
   recovers. Do not post a warning on every retry.

## 6. Domain model and message formats
**Order** fields: account name, symbol, price, size in tokens, size in USDT, direction, status.
- `size_usdt = price × qty`. For market orders or orders without a price, use the average or last
  fill price, falling back to mark price.
- **Direction** is one of **Open Long / Close Long / Open Short / Close Short** (plus **Flip** in
  one-way mode). Read the position mode per account from `GET /fapi/v1/positionSide/dual`, cache it,
  and refresh it on reconcile. Then work the direction out from the event fields: `S` side,
  `ps` positionSide, `R` reduceOnly, `cp` closePosition.
  - **Hedge mode** (`ps` = `LONG` / `SHORT`): the position side and the order side are enough.

    | side | positionSide | direction |
    |---|---|---|
    | BUY | LONG | Open Long |
    | SELL | LONG | Close Long |
    | SELL | SHORT | Open Short |
    | BUY | SHORT | Close Short |

  - **One-way mode** (`ps` = `BOTH`): the side alone is ambiguous, so also use the flags and the
    current stored position for that symbol:
    1. If `R` (reduceOnly) or `cp` (closePosition) is true, the order is a close: SELL is
       **Close Long**, BUY is **Close Short**.
    2. Otherwise compare with the current position amount `pos`:
       - `pos == 0`: BUY is **Open Long**, SELL is **Open Short**.
       - The side is the same as the position (BUY with `pos > 0`, SELL with `pos < 0`): **Open**
         (increase) in that direction.
       - The side is opposite and `qty <= |pos|`: **Close Long** / **Close Short**.
       - The side is opposite and `qty > |pos|`: **Flip Long→Short** / **Flip Short→Long**.
    3. Work out the direction **when the order is created**, store it in the `orders` row, and reuse
       it for the later updated and removed messages. That way the label stays stable even after the
       position changes.
  - Unit-test every row of both tables.
- Also show the order type (LIMIT, STOP_MARKET, TAKE_PROFIT…) and the stop price when there is one.

**Position** fields: account, symbol, direction, size (tokens), notional (USDT), entry price,
mark price, unrealized PnL, leverage.

Telegram messages use HTML parse mode. Escape all dynamic values. Example layouts:
```
🟢 NEW ORDER · main-acc
BTCUSDT · OPEN LONG · LIMIT
Price: 64,250.00 · Size: 0.015 BTC (963.75 USDT)

✏️ ORDER UPDATED · main-acc …      ❌ ORDER REMOVED (canceled) · main-acc …

📈 POSITION OPENED · main-acc
ETHUSDT · SHORT · 2.5 ETH (8,120.40 USDT) @ 3,248.16 · 10x

📉 POSITION CLOSED · main-acc
ETHUSDT · SHORT · realized PnL: +42.18 USDT (if available from the event)
```
Format numbers using the symbol's precision from `GET /fapi/v1/exchangeInfo`. Cache it and refresh
it every day.

## 7. Pinned summary message
- One message in the topic. Store its `message_id` in the DB.
- On first run, or if the message was deleted, send a new one and pin it (`disable_notification=True`).
- Content: grouped by account, a **Positions** section and an **Open orders** section, plus
  "Last updated: <UTC time>".
- Update it with `editMessageText` when state changes, and every `PINNED_REFRESH_SECONDS` to refresh
  mark price and PnL. **Debounce or coalesce** edits to at most one every few seconds. Skip the edit
  if the rendered text is unchanged (avoid Telegram's "message is not modified" error).
- Telegram's limit is 4096 chars. If the text is too long, summarize (e.g. count the orders per symbol)
  instead of cutting it off in the middle of a line.
- The bot must be a group admin with "Pin messages" rights. Put this in the README.

## 8. Pushover
- Send only on **position opened** and **position closed**, to **every** subscriber, using
  `POST https://api.pushover.net/1/messages.json` with `token`, `user`, `title`, `message`.
- Send to subscribers concurrently, each with its own error handling. If Pushover reports an invalid
  user key, log it and mark that subscriber inactive.

## 9. Storage (SQLite)
At minimum, these tables:
- `accounts(id, name UNIQUE, api_key_enc, api_secret_enc, status, last_error, created_at, created_by)`
- `subscribers(telegram_user_id PK, pushover_key, active, created_at, updated_at)`
- `orders(account_id, order_id, is_algo, symbol, side, position_side, type, price, stop_price, qty,
   filled_qty, status, reduce_only, direction, update_time, PK(account_id, order_id, is_algo))`.
  Holds open orders only; delete the row when the order is removed.
- `positions(account_id, symbol, position_side, amount, entry_price, mark_price, unrealized_pnl,
   leverage, update_time, PK(account_id, symbol, position_side))`
- `kv(key PK, value)` for `pinned_message_id` and other bot state.

Use WAL mode and one shared connection behind a repository layer. Never log decrypted secrets.

## 10. Project layout (suggested)
```
src/binance_monitor/
  __main__.py          # entrypoint: load config, migrate DB, start bot + monitors, graceful shutdown
  config.py
  db/ (connection.py, migrations/, repositories.py)
  crypto.py            # Fernet encrypt/decrypt
  binance/ (client.py, user_stream.py, models.py, events.py)
  monitor/ (manager.py, account_monitor.py, diff.py)   # pure diff logic, easy to unit-test
  notify/ (telegram_publisher.py, pinned.py, pushover.py, formatting.py)
  bot/ (router.py, admin.py, user.py, filters.py)
tests/
Dockerfile
docker-compose.yml
.env.example
.github/workflows/ci-cd.yml
README.md
```
Keep business logic (event → domain change → notification) in **pure functions**, separate from I/O.

## 11. Docker
- Multi-stage `Dockerfile` on `python:3.12-slim`. Run as a non-root user.
  Set `PYTHONUNBUFFERED=1` and `STOPSIGNAL SIGTERM`.
- `docker-compose.yml`: one service with `env_file: .env`, a named volume (or `./data`) mounted at
  `/data`, `restart: unless-stopped`, log rotation (`json-file`, max-size), and a healthcheck.
  For the healthcheck, the app writes a heartbeat timestamp to a file, and the check verifies it
  is fresh.
- Handle SIGTERM: close the WebSockets, flush the DB, and stop the bot polling.
- The bot uses **long polling**, so no inbound ports are needed.

## 12. CI/CD (GitHub Actions, `.github/workflows/ci-cd.yml`)
- **On PR and push:** install, `ruff check`, `ruff format --check`, `mypy`, `pytest`.
- **On push to `main`** (after the tests pass): build the image and push it to **GHCR**
  (`ghcr.io/<owner>/binance-monitor:latest` and `:<sha>`) with `docker/build-push-action` and
  layer caching.
- **Deploy job:** SSH to the VPS using repository secrets `VPS_HOST`, `VPS_USER`, `VPS_SSH_KEY`
  (and optionally `VPS_PORT`). On the VPS: `cd /opt/binance-monitor && docker compose pull &&
  docker compose up -d && docker image prune -f`. The `.env` lives **only on the VPS**; CI never
  sees it. Use a GitHub `environment: production`. Run deploys one at a time
  (`concurrency` group).
- Add `deploy/docker-compose.prod.yml` that uses the GHCR image instead of building locally.
- In the README, document the one-time VPS setup: install Docker, create `/opt/binance-monitor`,
  copy the compose file and `.env`, run `docker login ghcr.io` with a read-only PAT if the repo is
  private, and add the deploy SSH key.

## 13. Tests (required)
- Unit tests for:
  - Order event → lifecycle mapping (new, amendment, filled, canceled, expired, algo). Include a
    test that a partial fill produces **no** message.
  - Position diff (open, close, flip, resize) for one-way and hedge mode.
  - Direction and USDT size calculation.
  - Message formatting and HTML escaping.
  - Pinned summary rendering, including the over-4096 case.
  - Fernet round-trip.
  - Repositories, on a temporary SQLite file.
  - Reconciliation diff.
- Use recorded or sample JSON payloads from the Binance docs as fixtures.
- Mock Binance REST, Pushover and Telegram. No real network in tests.
- Command handler tests: admin check, secret message deleted, `/subscribe` validation,
  `/unsubscribe`.

## 14. Security checklist
- In the README, recommend **read-only** Binance API keys restricted to the VPS IP.
- Delete `/add_account` messages, never log secrets, and print keys masked (`abcd…wxyz`).
- Admin commands work only in private chat and only for `ADMIN_IDS`.
- `.env` and `*.db` go in `.gitignore` and `.dockerignore`.

## 15. Definition of done
- `docker compose up --build` starts the bot with a valid `.env`. `/add_account` in DM starts
  monitoring. Opening or cancelling a test order on Binance produces topic messages and updates the
  pinned message. Opening or closing a position also triggers Pushover for subscribers.
- Restarting the container does **not** post existing orders or positions again.
- CI is green, and a push to `main` deploys to the VPS.
- The README covers setup, the `.env` reference, the Telegram group/topic setup (how to find
  `TELEGRAM_TOPIC_ID`, and the bot's admin rights), the commands, and deployment.

Before you write any code, briefly outline your plan and list anything in the current Binance API docs
that differs from this prompt. Then implement it.
