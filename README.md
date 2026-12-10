# 🎬 FilmStash Bot

A personal movie tracker for Telegram. Log what you watch, rate it 1–10, and
the bot enriches every entry with metadata from **TMDB** and stores it in
**Supabase** (cloud PostgreSQL).

Each user's library is private — every query is scoped by the Telegram numeric
`user_id`.

---

## Features

| Command | Description |
|---|---|
| `/start` | Welcome message, usage help, and a button to open the Mini App dashboard. |
| `/help` | Alias for `/start`. |
| `/add <Title> [Year] <Rating>` | Looks the title up on TMDB, saves it, replies with a poster card. Asks which film you mean when a title is shared. |
| `/list` | The 10 most recent movies **you** logged. |
| `/search <Title>` | Checks whether **you** already logged a movie and shows your rating + plot. |
| `/remove <Title>` | Deletes a movie from **your** stash (case-insensitive exact title match, with a picker when two films share the name). |

> **Same title, different film.** *Dune* (1984) and *Dune* (2021) are two
> different movies that a title alone cannot tell apart, so every row also
> stores TMDB's movie id (`tmdb_id`) and the release year. When a lookup returns
> several films with the same exact title, the bot shows an inline keyboard
> (`Dune (1984)` / `Dune (2021)`) and saves whichever one you tap — nothing is
> written before you choose. Add the year to skip the question:
> `/add Dune 2021 8`.

---

## Project layout

```
filmstash-bot/
├── main.py                  # Entry point (App init + webhook/polling runner)
├── config.py                # Environment loading & validation
├── requirements.txt         # Runtime dependencies
├── requirements-dev.txt     # Dev-only tooling (ruff, mypy)
├── render.yaml              # Render Blueprint (one-click deploy)
├── schema.sql               # Supabase table + indexes + RLS
├── .env.example             # Template for your secrets
├── README.md
│
├── handlers/                # Telegram command and callback handlers
│   ├── __init__.py          # Exports `register_all_handlers(app)`
│   ├── start.py             # /start, /help, main menu with Mini App button
│   ├── movies.py            # /add, /list, /search, /remove
│   ├── movie_flow.py        # Shared save/remove tail + picker keyboards & state
│   └── callbacks.py         # Inline keyboard handling & pagination
│
├── services/                # Data and external API abstraction layer
│   ├── __init__.py
│   ├── supabase_client.py   # Supabase CRUD for movies
│   ├── tmdb_client.py       # TMDB API calls (search, candidate ranking, details)
│   └── backfill_tmdb_ids.py # One-off migration: fill in tmdb_id for old rows
│
├── web/                     # Mini App / Web Dashboard static frontend
│   └── index.html           # Single-page web dashboard
│
└── utils/                   # Helper utilities
    ├── __init__.py
    └── formatters.py        # Card formatting, rating stars, Markdown/HTML builders
```

### Architecture

```
Telegram ──► handlers/ ──► services/ ──► TMDB API
                 │              │
                 │              └──────► Supabase (movies table)
                 │
                 └──► utils/formatters.py  (presentation)
```

- **`config.py`** is the single source of truth for environment variables. It
  loads `.env`, parses `PORT` (default `10000`), and exposes
  `validate_config()` which fails fast on missing secrets.
- **`services/`** owns every external call. Handlers never build Supabase
  queries or TMDB requests directly.
- **`handlers/`** stay lean: read input → call a service → format → reply.
- **`utils/`** turns raw data into Telegram-ready HTML.
- **Import direction is one-way:** `handlers → services → config`. `services`
  never imports `handlers`, so there are no circular imports.

---

## ⚠️ Prerequisites — read this first

The bot will **not** work until all four of these are done. Three are accounts
you must create; the fourth is a **manual database step** that no script can do
for you.

| # | Prerequisite | Who does it |
|---|---|---|
| 1 | Telegram bot token from @BotFather | You (manual) |
| 2 | TMDB API key | You (manual) |
| 3 | Supabase project created | You (manual) |
| 4 | **`schema.sql` executed in the Supabase SQL Editor** | **You (manual)** |

**Step 4 is the one people miss.** [`schema.sql`](schema.sql:1) is a *file you
run*, not something that applies itself. Until you paste it into the Supabase
SQL Editor and click **Run**, the `movies` table does not exist and every
`/add` fails with:

```
PGRST205: Could not find the table 'public.movies' in the schema cache
```

If you see that error, jump to [Setup step 3](#3-create-the-supabase-database).

---

## Setup

### 1. Create the Telegram bot

1. Message [@BotFather](https://t.me/BotFather) on Telegram.
2. Send `/newbot`, follow the prompts, and copy the **HTTP API token**.

### 2. Get a TMDB API key

1. Create an account at [themoviedb.org](https://www.themoviedb.org/).
2. Go to **Settings → API** and request a key (choose the *Developer* plan).
3. Copy the **API Key (v3 auth)**.

### 3. Create the Supabase database

1. Create a project at [supabase.com](https://supabase.com/).
2. Open **SQL Editor → New query**, paste the contents of [`schema.sql`](schema.sql:1), and click **Run**.
   You should see `Success. No rows returned`.
3. **Verify the table was created.** Run this in the same SQL Editor:

   ```sql
   select column_name, data_type, is_nullable
   from information_schema.columns
   where table_schema = 'public' and table_name = 'movies'
   order by ordinal_position;
   ```

   You should get **11 rows**: `id`, `user_id`, `username`, `title`,
   `tmdb_id`, `release_year`, `personal_rating`, `imdb_rating`, `poster_url`,
   `plot`, `created_at`.
   If you get 0 rows, the script did not run — repeat step 2.
4. From **Project Settings → API**, copy:
   - **Project URL** → `SUPABASE_URL`
   - **`service_role` key** → `SUPABASE_KEY`

> ⚠️ The `service_role` key bypasses Row Level Security. Keep it server-side
> only — never ship it in a browser or mobile app.

### 3b. Upgrading a database created by an older version

If your `movies` table already exists (it has **9** columns and no `tmdb_id`),
the bot will refuse to save anything until it is migrated. `/add` replies:

> 💾 Your database needs an update before I can save movies.

Fix it in two steps.

**1. Apply the schema change.** Re-running the whole of [`schema.sql`](schema.sql:1)
is safe — every statement is idempotent — or run just the two lines that
matter:

```sql
alter table public.movies add column if not exists tmdb_id integer;
alter table public.movies add column if not exists release_year integer;

-- Uniqueness is per movie id, not per title, so Dune 1984 and Dune 2021 can
-- coexist. Partial, because pre-migration rows have no id.
create unique index if not exists movies_user_id_tmdb_id_uniq
    on public.movies (user_id, tmdb_id)
    where tmdb_id is not null;
```

**2. (Optional) Backfill the existing rows.** Old rows keep `tmdb_id = null`;
they stay valid and `/remove` still handles them as a title-wide "legacy"
group, but they cannot be disambiguated. To upgrade them, run the migration
from your machine while `.env` is loaded:

```cmd
.venv\Scripts\python.exe -m services.backfill_tmdb_ids           # dry run, shows the plan
.venv\Scripts\python.exe -m services.backfill_tmdb_ids --apply   # writes the ids
```

The dry run prints one line per row (`would become Dune (2021) [tmdb 438631]`)
and touches nothing. Rows whose title matches several films are reported and
**skipped** — guessing there would attach the wrong movie. Rows you already have
under a real id are reported as duplicates and left alone.

### 4. Configure the environment

```cmd
copy .env.example .env
```

Then edit `.env`:

```dotenv
TELEGRAM_BOT_TOKEN=123456789:AA...
SUPABASE_URL=https://your-project-ref.supabase.co
SUPABASE_KEY=eyJhbGciOi...
TMDB_API_KEY=abcdef123456...
```

### 5. Install and run

```cmd
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

On macOS/Linux use `source .venv/bin/activate` instead.

You should see `Starting FilmStash bot in POLLING mode (no WEBHOOK_URL set)…`
and then `Application started`. Open your bot in Telegram and send `/start`.

---

## Deploying to Render (webhook mode)

Locally the bot uses **long polling**: it repeatedly asks Telegram "any new
messages?". That needs no public URL, but it requires a process that stays
alive forever. Render's free tier **spins a web service down after ~15 minutes
of inactivity**, which kills a polling loop — and a sleeping bot cannot poll.

The fix is **webhooks**: instead of the bot asking Telegram, Telegram pushes
each update to a public HTTPS URL that Render hosts. The bot then only needs to
answer HTTP requests, which is exactly what a web service is for.

The same [`main.py`](main.py:1) supports both. **The mode is chosen purely from
the environment**: set `WEBHOOK_URL` and the bot serves webhooks; leave it unset
and it polls. No code changes, no flags.

### How the pieces fit together

```
Telegram  ──HTTPS POST──►  https://filmstash.onrender.com/<TELEGRAM_BOT_TOKEN>
                                        │
                            Render edge (TLS termination)
                                        │  plain HTTP
                                        ▼
                            0.0.0.0:10000  (your container)
                                        │
                                    main.py
```

The webhook path is the bot token itself, so the endpoint is unguessable and
`url_path` / `webhook_url` can never drift apart.

| Variable | Value | Why |
|---|---|---|
| `WEBHOOK_URL` | `https://filmstash.onrender.com` | Public base URL. **Setting this is what enables webhook mode.** No trailing slash, no path. |
| `PORT` | `10000` | Render injects this and routes public traffic to it. The bot reads `PORT` automatically; `10000` is the fallback. |
| `WEBHOOK_LISTEN` | `0.0.0.0` | Bind all interfaces so Render's router can reach the process. `127.0.0.1` would be unreachable. |
| `WEBHOOK_SECRET` | *(random string)* | Optional but recommended. Telegram sends it in a header; the bot rejects mismatches. |

> ⚠️ Telegram **only** delivers to HTTPS. An `http://` `WEBHOOK_URL` is rejected
> at startup with a clear message rather than a cryptic API error.

### Option A — Blueprint (recommended)

[`render.yaml`](render.yaml:1) is already in the repo.

1. Push this branch to GitHub.
2. Render Dashboard → **New** → **Blueprint** → select the repo.
3. Render reads [`render.yaml`](render.yaml:1) and prompts for the secrets
   marked `sync: false`: `TELEGRAM_BOT_TOKEN`, `SUPABASE_URL`, `SUPABASE_KEY`,
   `TMDB_API_KEY`, `WEBHOOK_SECRET`.
4. Click **Apply**. Render builds and starts the service.

### Option B — Manual web service

1. Render Dashboard → **New** → **Web Service** → connect the repo.
2. **Runtime:** Python 3 · **Build Command:** `pip install -r requirements.txt`
   · **Start Command:** `python main.py`
3. Add the environment variables from the table above, plus the four secrets
   from [Setup](#4-configure-the-environment).
4. Deploy.

### Generating a webhook secret

```cmd
.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(32))"
```

Paste the output into `WEBHOOK_SECRET` on Render.

### Verifying the webhook is registered

Ask Telegram what it currently has for your bot (replace the token):

```cmd
curl "https://api.telegram.org/bot<YOUR_TOKEN>/getWebhookInfo"
```

A healthy response looks like:

```json
{
  "ok": true,
  "result": {
    "url": "https://filmstash.onrender.com/<YOUR_TOKEN>",
    "has_custom_certificate": false,
    "pending_update_count": 0
  }
}
```

If `url` is empty, `WEBHOOK_URL` is not set on Render. If
`last_error_message` is present, it names the cause (usually a 502 while the
service was still booting, or a path mismatch).

### Switching back to polling

Delete the `WEBHOOK_URL` variable on Render (or leave it blank locally) and
restart. The bot logs `POLLING mode` and calls `getUpdates` again. Telegram
drops the webhook automatically once polling starts.

> ⚠️ **Never run polling and webhooks at the same time.** Two instances
> consuming the same bot's updates produce
> `Conflict: terminated by other getUpdates request`. If you deploy to Render,
> stop any local `python main.py` that is still running.

### Free-tier caveat

Render's free web services sleep after ~15 minutes idle. The first message
after a sleep can take ~30–60 seconds while the container boots, and Telegram
will retry the delivery. This is expected; the update is not lost. A paid
instance (or an external uptime pinger) removes the cold start.

---

## Mini App dashboard

[`web/index.html`](web/index.html:1) is a single-page dashboard that Telegram
renders inside the client. `/start` attaches an `InlineKeyboardButton` with a
`web_app` payload pointing at `WEBHOOK_URL`, so the button appears only when an
HTTPS base URL is configured.

The page is a **static shell**: it bootstraps `Telegram.WebApp`, greets the
user, and renders an empty state. Wiring it to live data requires a backend
endpoint that validates Telegram `initData` and queries Supabase with the
user's Telegram id — see the note in the file.

---

## Usage examples

```
/add The Matrix 9
/add Blade Runner 2049 10
/add Dune 2021 8
/list
/search Inception
/remove The Matrix
```

The rating is always the **last** token, so multi-word titles work without
quotes. A four-digit token just before the rating is read as a release year
(`/add Dune 2021 8` targets the remake); if no film with that year exists the
bot retries with the year as part of the title, so `/add Blade Runner 2049 9`
still finds *Blade Runner 2049*. `/remove` takes the whole title as its argument.

When a title is shared by several films, both `/add` and `/remove` answer with
an inline keyboard instead of acting:

```
🤔 2 matching movies for “Dune”.
Which one did you mean?

1. Dune (2021) — TMDB 7.8/10
2. Dune (1984) — TMDB 6.2/10
```

Tapping a button carries the TMDB id (`pick:438631` / `del:841`), so the bot
saves or deletes exactly that film. The menu expires after 10 minutes and can
only be used once, so a double tap cannot add or remove the same movie twice.

---

## How it works

- **Async everywhere.** `python-telegram-bot` v20+ runs on `asyncio`. The
  blocking `requests` and `supabase` calls are dispatched with
  `asyncio.to_thread`, so a slow network call never freezes the bot for other
  users.
- **Multi-user isolation.** Every read and write filters on `user_id`
  (the Telegram numeric id). `username` is stored for display only and is never
  used for authorization.
- **Graceful degradation.** Missing TMDB matches, invalid ratings, malformed
  commands and infrastructure failures each produce a friendly message; the
  technical detail goes to the log.

---

## Database schema

| Column | Type | Notes |
|---|---|---|
| `id` | `uuid` | Primary key, `gen_random_uuid()`. |
| `user_id` | `bigint` | Telegram numeric id. **NOT NULL.** |
| `username` | `text` | Telegram `@username` (nullable). |
| `title` | `text` | **NOT NULL.** Not unique — remakes share titles. |
| `tmdb_id` | `integer` | TMDB movie id: the movie's real identity. Nullable for rows written before it existed. |
| `release_year` | `integer` | TMDB release year, shown next to the title to tell remakes apart. |
| `personal_rating` | `integer` | **NOT NULL**, `CHECK (1..10)`. |
| `imdb_rating` | `numeric(3,1)` | TMDB `vote_average`, nullable. |
| `poster_url` | `text` | Full TMDB CDN URL. |
| `plot` | `text` | TMDB overview. |
| `created_at` | `timestamptz` | Defaults to `now()`. |

Uniqueness is enforced by the partial index `movies_user_id_tmdb_id_uniq` on
`(user_id, tmdb_id) where tmdb_id is not null` — one entry per user per movie,
not per title. That is why `Dune (1984)` and `Dune (2021)` can sit side by side.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Missing required environment variables` | You didn't create `.env` or a key is blank. |
| `TMDB rejected the API key (401)` | Wrong `TMDB_API_KEY`; use the **v3** key. |
| `Database is not configured` | `SUPABASE_URL` / `SUPABASE_KEY` missing. |
| `Could not save the movie` | `schema.sql` wasn't run, or the key lacks write access. |
| `PGRST205: Could not find the table 'public.movies'` | `schema.sql` was never run. See [Setup step 3](#3-create-the-supabase-database). |
| `PGRST204: Could not find the 'tmdb_id' column` | The table predates this version. Run [Setup step 3b](#3b-upgrading-a-database-created-by-an-older-version). |
| `/add` says "Your database needs an update" | Same fix: apply the `tmdb_id` / `release_year` migration. |
| `42501: new row violates row-level security policy` | You're using the `anon` key. Switch to `service_role`. See below. |
| Bot silent | Check the token, and that only one instance is polling. |
| `Conflict: terminated by other getUpdates request` | A second bot instance is polling. Kill stray `python.exe` processes. |
| `RuntimeError: There is no current event loop in thread 'MainThread'` | See below. |
| `WEBHOOK_URL must start with https://` | Telegram only delivers to HTTPS. Fix the value on Render. |
| `getWebhookInfo` shows an empty `url` | `WEBHOOK_URL` is not set on the host, so the bot is polling. |
| Webhook returns 502 on Render | The service was still booting. Telegram retries; check the Render logs. |
| Webhook returns 403 | `WEBHOOK_SECRET` on Render does not match the registered webhook. |
| Bot replies twice | Two instances are running (e.g. Render **and** a local `python main.py`). |
| `Port scan timeout reached, no open ports detected` | The bot started in **polling** mode, which opens no port. See below. |

### `Port scan timeout reached, no open ports detected`

Render could not find a listening port, so it killed the deploy. This means the
bot started in **polling** mode instead of webhook mode — polling makes only
outbound calls and never binds a port.

Confirm it in the Render **Logs** tab. You will see:

```
Starting FilmStash bot in POLLING mode (no WEBHOOK_URL set)…
```

That line is printed only when `WEBHOOK_URL` is empty, so the cause is one of
these three:

**1. `WEBHOOK_URL` is not set on the service.** Go to **Environment** and add it:

```
WEBHOOK_URL = https://filmstash.onrender.com
```

**2. The service was created manually, so `render.yaml` is ignored.** Render only
reads [`render.yaml`](render.yaml:1) for services it provisions from a
**Blueprint** (Dashboard → **New** → **Blueprint**). If you created the service
with **New** → **Web Service**, the file is never read and **none** of its
`envVars` are applied — including `WEBHOOK_URL`.

Fix it either way:

- **Keep the manual service** and add the variables by hand under
  **Environment**. At minimum `WEBHOOK_URL`; add `WEBHOOK_SECRET` too if you want
  the secret-token check. `PORT` is injected by Render automatically.
- **Or recreate it as a Blueprint** so [`render.yaml`](render.yaml:1) manages the
  env vars for you.

**3. Render is building a branch that has no `render.yaml`.** Render reads
[`render.yaml`](render.yaml:1) *from the branch it is deploying*. If that branch
does not contain the file, none of the Blueprint's env vars are applied — and the
bot silently falls back to polling.

### `RuntimeError: There is no current event loop in thread 'MainThread'`

This is a **Python version mismatch**, not a bug in the bot.

Python 3.14 removed the implicit event loop that `asyncio.get_event_loop()`
used to create on demand. `python-telegram-bot` releases up to 21.11 still call
that API inside `run_polling()`, so on Python 3.13+ they crash immediately
after printing `Starting FilmStash bot…`.

Fix — upgrade the library (the pinned version in `requirements.txt` already
does this):

```cmd
.venv\Scripts\python.exe -m pip install --upgrade "python-telegram-bot>=22.0"
```

You need **Python 3.10+** and **python-telegram-bot 22.x** on Python 3.13+.

### `42501: new row violates row-level security policy for table "movies"`

You are using the **`anon`** key instead of the **`service_role`** key.

[`schema.sql`](schema.sql:78) enables Row Level Security with **no permissive
policies**. That is deliberate: it means a leaked `anon` key cannot read or
write the table. The bot is designed to connect with `service_role`, which
bypasses RLS entirely.

**Fix** — swap the key:

1. Supabase Dashboard → **Project Settings** → **API**
2. Under **Project API keys**, reveal and copy the **`service_role`** key
3. Replace `SUPABASE_KEY` in `.env`
4. Restart the bot

The bot detects this at startup and logs a warning, so you'll see it before
the first `/add`:

```
WARNING | filmstash.config | SUPABASE_KEY holds the 'anon' key. Row Level
Security will block all reads and writes. Switch to the 'service_role' key.
```

To check which key you have at any time:

```cmd
.venv\Scripts\python.exe -c "import config; print(config.supabase_key_role())"
```

> ⚠️ The `service_role` key bypasses all security. Keep it server-side only.

<details>
<summary>Alternative: keep the <code>anon</code> key (not recommended)</summary>

You can instead add policies permitting the `anon` role. This is **less
secure** — the `anon` key is designed to be public, so these policies make your
table world-writable to anyone holding it.

```sql
create policy "anon can read movies"
    on public.movies for select
    to anon using (true);

create policy "anon can insert movies"
    on public.movies for insert
    to anon with check (true);
```

</details>
