# nightlight-notifier

Watches the Dead by Daylight "Shrine of Secrets" API (`api.nightlight.gg/v1/shrine`)
and pings you via email/ntfy/Discord/Telegram/etc. (via [shoutrrr](https://shoutrrr.nickfedor.com/))
whenever it rotates.

Also supports:

- **Favorites** — get a special separate alert when a perk you care about shows up.
- **Tier alerts** — get a separate alert when a perk is `high` or `veryhigh` *usage* tier
  (the API's own `usage_tier` field — but note this reflects pick **rate**, not quality;
  free/base-kit perks look "high" just because everyone owns and uses them).
- **Custom rating DB** — bring your own SQLite database of perk *quality* ratings and a
  fully configurable comparison rule (column, comparator, threshold), so you're not stuck
  with the API's usage-based tiers. See below.

## Quick start

```bash
cp .env.example .env
# edit .env - at minimum set SHOUTRRR_URLS

# optional: build your ratings DB
cp sample_ratings.csv ratings.csv
# edit ratings.csv with your own perk grades
python3 init_db.py ratings.csv ratings.db

docker compose up -d --build
```

State (last-seen shrine) is persisted to `./data/state.json` so it survives restarts
and you won't get a duplicate notification after a redeploy.

## Configuration

All config is via environment variables — see `.env.example` for the full list with
examples. The important ones:

| Variable                   | What it does                                                                                                                     |
| -------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `SHOUTRRR_URLS`          | Comma-separated shoutrrr service URL(s) for general "shrine changed" alerts                                                      |
| `FAVORITE_PERKS`         | Comma-separated perk names — special alert when one appears                                                                     |
| `FAVORITE_SHOUTRRR_URLS` | Optional separate destination for favorite alerts                                                                                |
| `MIN_TIER`               | `low`/`average`/`high`/`veryhigh` — alert when a perk is this tier or better                                            |
| `TIER_SHOUTRRR_URLS`     | Optional separate destination for tier alerts                                                                                    |
| `NOTIFY_ON_ANY_CHANGE`   | Set`false` to only get favorite/tier alerts, not the general one                                                               |
| `POLL_INTERVAL_SECONDS`  | How often to check (default hourly; the shrine rotates weekly but this catches it promptly and tolerates occasional API hiccups) |

### shoutrrr URL formats

A few examples (comma-separate multiple to notify to more than one place at once):

```
# Email via SMTP
smtp://username:password@smtp.example.com:587/?from=notify@example.com&to=you@example.com

# ntfy.sh (or self-hosted)
ntfy://ntfy.sh/your-topic-name
ntfy://:accesstoken@your.ntfy.server/your-topic

# Discord webhook
discord://webhook-token@webhook-id

# Telegram
telegram://bot-token@telegram?chats=@your-channel
```

Full service list & syntax: https://shoutrrr.nickfedor.com/latest/services/overview/

You can test a URL directly once the container's built:

```bash
docker compose run --rm nightlight-notifier shoutrrr send \
  --url "ntfy://ntfy.sh/your-topic" --message "test"
```

## Custom rating DB — how it works

The API's `usage_tier` tells you how often a perk gets picked, which mostly tracks
"is this perk free/base-kit," not "is this perk good." If you want alerts based on your
own opinion of perk quality instead, use the rating DB feature.

1. Fill in `sample_ratings.csv` (or your own CSV) with columns `perk_name,rating` (extra
   columns like `notes` are fine, they're just stored, not used):

   ```csv
   perk_name,rating
   Windows of Opportunity,S
   Tinkerer,C
   ```
2. Build the SQLite db:

   ```bash
   python3 init_db.py ratings.csv ratings.db
   ```
3. Set in `.env`:

   ```bash
   RATING_DB_PATH=/data/ratings.db
   RATING_COMPARATOR=>=
   RATING_THRESHOLD=A
   RATING_VALUE_MODE=ordinal
   RATING_ORDER=F,D,C,B,A,S
   ```

   This alerts whenever a shrine perk's rating is `A` or `S`.
4. `docker-compose.yml` already mounts `./ratings.db` read-only into the container at
   `/data/ratings.db` — to update ratings later, just edit your CSV, re-run `init_db.py`,
   and the *next poll* picks up the change automatically (no restart needed, since the db
   is read fresh from disk each check).

### Customizing the rule further

Every part of the lookup is config-driven, not hardcoded:

| Variable                 | Purpose                                                          |
| ------------------------ | ---------------------------------------------------------------- |
| `RATING_TABLE`         | SQLite table name (default`ratings`)                           |
| `RATING_VALUE_COLUMN`  | Column holding the rating (default`rating`)                    |
| `RATING_MATCH_FIELD`   | Shrine perk field to match on:`name` or `id`                 |
| `RATING_MATCH_COLUMN`  | DB column that field is matched against (default`perk_name`)   |
| `RATING_COMPARATOR`    | `>=` `>` `<=` `<` `==` `!=`                          |
| `RATING_THRESHOLD`     | The value to compare against, e.g.`A`, `7`, `viable`       |
| `RATING_VALUE_MODE`    | `ordinal` (rank in `RATING_ORDER`), `numeric`, or `text` |
| `RATING_ORDER`         | Low-to-high order for ordinal mode, e.g.`F,D,C,B,A,S`          |
| `RATING_SHOUTRRR_URLS` | Optional separate notification destination                       |

Examples of rules you could set up this way, just by changing env vars:

- Numeric 1–10 scores: `RATING_VALUE_MODE=numeric`, `RATING_COMPARATOR=>=`, `RATING_THRESHOLD=8`
- Only exact "meta" tag: `RATING_VALUE_MODE=text`, `RATING_COMPARATOR===`, `RATING_THRESHOLD=meta`
- Match by perk ID instead of name (if your db is keyed by ID): `RATING_MATCH_FIELD=id`,
  `RATING_MATCH_COLUMN=perk_id`

If your table/column names or schema differ, just point the variables at them — no code
changes required.

## Testing (without waiting for a weekly rotation)

You don't have to wait a week to know if it works. Two ways:

### 1. Test just the notification delivery (shoutrrr itself)

```bash
docker compose run --rm nightlight-notifier shoutrrr send \
  --url "ntfy://ntfy.sh/your-topic" --message "test"
```

If this doesn't arrive, the problem is your shoutrrr URL/credentials, not the app logic.

### 2. Test the full pipeline (fetch → diff → favorites → tier → rating → send)

Run the container once with `RUN_ONCE=true FORCE_NOTIFY=true`. `FORCE_NOTIFY` makes it treat
the *current* live shrine as "changed" even though it isn't, so you get real notifications
right now, built from whatever's actually in the shrine this week - a genuine end-to-end test
of your favorites/tier/rating rules against real data:

```bash
docker compose run --rm -e RUN_ONCE=true -e FORCE_NOTIFY=true nightlight-notifier
```

This does **not** corrupt your saved state — it just re-saves the same (unchanged) shrine data,
so your next real scheduled check still detects the *next actual* rotation normally.

Note: if this is truly the very first time you've ever run the container (no `data/state.json`
yet), also add `-e NOTIFY_ON_FIRST_RUN=true` for the force-test to fire, since first-run
notifications are suppressed by default.

Check the logs either way:

```bash
docker compose logs -f
```

## Email setup (SMTP)

shoutrrr's email format:

```
smtp://username:password@host:port/?from=you@example.com&to=you@example.com
```

**Gmail example** — Gmail blocks your normal password for this; you need an
[App Password](https://myaccount.google.com/apppasswords) (requires 2FA enabled on the account):

```
SHOUTRRR_URLS=smtp://youraddress%40gmail.com:xxxxxxxxxxxxxxxx@smtp.gmail.com:587/?from=youraddress@gmail.com&to=youraddress@gmail.com
```

Notes:

- The `@` in your Gmail address must be URL-encoded as `%40` in the username portion (it's
  inside the `user:pass@host` part of the URL, so a literal `@` would break parsing).
- The app password is the 16-character one Google generates, spaces removed.
- Port `587` uses STARTTLS automatically; `smtp.gmail.com:465` also works with implicit TLS
  (`&encryption=ImplicitTLS`).
- `from` and `to` can be different addresses too — e.g. send from a dedicated account to your
  main inbox.
- Other providers (Outlook, a self-hosted mail server, etc.) work the same way — just swap the
  host/port and use whatever password/app-password that provider requires.

Test it directly before wiring it into the app:

```bash
docker compose run --rm nightlight-notifier shoutrrr send \
  --url "smtp://youraddress%40gmail.com:xxxxxxxxxxxxxxxx@smtp.gmail.com:587/?from=youraddress@gmail.com&to=youraddress@gmail.com" \
  --message "test email"
```

## Multiple notification methods at once

Yes — `SHOUTRRR_URLS` (and `FAVORITE_SHOUTRRR_URLS` / `TIER_SHOUTRRR_URLS` /
`RATING_SHOUTRRR_URLS`) all accept a **comma-separated list** of shoutrrr URLs, so a single alert
can go to email + ntfy + Discord simultaneously:

```
SHOUTRRR_URLS=smtp://user:pass@smtp.gmail.com:587/?from=you@gmail.com&to=you@gmail.com,ntfy://ntfy.sh/your-topic,discord://token@channelid
```

This is parsed correctly even though the SMTP URL itself contains commas in its own query
string (e.g. multiple `to=` recipients) — only commas that start a *new* `scheme://` are treated
as a separator between services.

You can also point different alert types at different destinations - e.g. get every rotation
by email, but only your favorite-perk hits pushed to your phone via ntfy:

```
SHOUTRRR_URLS=smtp://user:pass@smtp.gmail.com:587/?from=you@gmail.com&to=you@gmail.com
FAVORITE_SHOUTRRR_URLS=ntfy://ntfy.sh/your-topic
```

## How change detection works

Each poll, the app fetches the shrine, builds a signature from the 4 perk IDs, and
compares it to the last saved state. If it differs:

1. If `NOTIFY_ON_ANY_CHANGE=true`, sends a general notification listing all 4 perks.
2. If any perk's name matches your `FAVORITE_PERKS` list, sends a separate "favorite
   perk!" alert.
3. If any perk's `usage_tier` is `>= MIN_TIER`, sends a separate "high tier!" alert.
4. Saves the new state.

On the very first run there's nothing to compare against, so by default it just
captures the baseline silently (set `NOTIFY_ON_FIRST_RUN=true` to get alerts
immediately on first deploy too).

## Running without Docker Compose

```bash
docker build -t nightlight-notifier .
docker run -d --name nightlight-notifier \
  --restart unless-stopped \
  -v $(pwd)/data:/data \
  --env-file .env \
  nightlight-notifier
```

## Logs

```bash
docker compose logs -f
```

## Last Words

This project was made using Claude AI, it may have some bugs, if there are any, please fill out an issue and I will look at how to fix them
All pull requests are welcome, I am not super skilled as a programmer so people who are may be able to make the code better. ❤️
