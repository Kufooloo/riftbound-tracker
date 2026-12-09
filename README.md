# Riftbound tracker

Collects Riftbound posts and card prices so sentiment and price moves can be compared over time.
This is **phase 1**: data collection only. LLM tagging, the dashboard and Discord alerts come in phase 2.

What runs today:

| Job | Source | Schedule |
| --- | --- | --- |
| `catalog` | [Riftcodex](https://riftcodex.com) card list, builds the alias dictionary | daily 05:10 |
| `prices` | TCGplayer prices via [TCGCSV](https://tcgcsv.com) (only when TCGCSV has updated) | checks every 2 h |
| `bluesky` | Bluesky `searchPosts` for each query in `BLUESKY_QUERIES` | every 30 min |
| `youtube` | YouTube Data API: new videos, stats, top comments | every 3 h |
| `decks` | Tournament standings and decklists from [TopDeck.gg](https://topdeck.gg) | every 6 h |

Every post is stored raw, and any card or legend names it contains are saved as candidate
mentions (`mention.method = 'alias'`). Phase 2 confirms them with an LLM and adds sentiment.

## Run on Unraid

You need the **Docker Compose Manager** plugin (Apps tab), or SSH access with `docker compose`.

1. Copy this folder to the server, for example `/mnt/user/appdata/riftbound-tracker/app`.
2. `cp .env.example .env` and edit it:
   - `POSTGRES_PASSWORD`: any strong password.
   - `DATA_DIR`: where the database files live (default `/mnt/user/appdata/riftbound-tracker`).
   - `TZ`: your time zone.
   - `YOUTUBE_API_KEY`: optional, see below.
   - `BLUESKY_HANDLE` and `BLUESKY_APP_PASSWORD`: optional, see below.
3. Start it: `docker compose up -d --build`
4. Check it: `docker compose logs -f collector` and `docker compose exec collector rbt status`

The collector runs every job once at start-up, then on the schedule above.

### One-time price history backfill

TCGCSV keeps a daily archive of all TCGplayer prices back to February 2024. Load Riftbound's
history once (each day's archive is downloaded only once and skipped on re-runs):

```
docker compose exec collector rbt backfill --start 2025-07-01
```

It downloads one archive per day, 15 seconds apart, and waits 11 minutes if TCGCSV says to slow down.
A year of history takes a few hours. If it stops, run the same command again: finished days are skipped.

### Optional keys

- **YouTube:** in [Google Cloud Console](https://console.cloud.google.com/), create a project, enable
  "YouTube Data API v3", then create an API key. Free quota is 10,000 units a day; this app uses
  far less.
- **TopDeck.gg:** create a free key at [topdeck.gg/developers](https://topdeck.gg/developers) and set
  `TOPDECK_API_KEY`. TopDeck's [developer terms](https://topdeck.gg/developer-terms) require a visible
  credit and link to TopDeck.gg wherever the data is shown (the phase 2 dashboard will include it),
  and forbid selling the data. Player names are not stored.
- **Bluesky:** search often refuses anonymous requests (HTTP 403), so set an app password (Bluesky Settings, Privacy and security,
  App passwords) and set `BLUESKY_HANDLE` and `BLUESKY_APP_PASSWORD`.

## Commands

```
rbt init-db     create or update tables
rbt catalog     sync the card catalog
rbt prices      sync today's prices (--force to ignore the last-updated check)
rbt backfill    --start YYYY-MM-DD [--end YYYY-MM-DD]
rbt bluesky     collect Bluesky posts
rbt youtube     collect YouTube videos and comments
rbt decks       collect tournament decklists from TopDeck.gg
rbt run-once    run every collector once
rbt schedule    run everything on a schedule (the container default)
rbt status      row counts and the latest run of each job
```

## Database

Postgres 16 with TimescaleDB. Tables are in `db/init/001_schema.sql`: `entity`, `entity_alias`,
`tcg_product`, `price_snapshot`, `author`, `post`, `mention`, `deck_result`, `signal_daily`,
`collector_state` and `collector_run`. Port `5433` on the server is open on your LAN for a SQL
client such as DBeaver; remove the `ports` line in `docker-compose.yml` if you don't want that.

## Development

```
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
RBT_TEST_DATABASE_URL=postgresql://user@localhost:5432/rbt_test pytest
```

Integration tests need an empty Postgres database and mock all HTTP calls.

## Not done yet

- X and Reddit: skipped by decision (X costs money, Reddit's public API is closing).
- Phase 2: LLM tagging and sentiment, nightly signals, Streamlit dashboard, Discord alerts.

## Data source notes

- TCGCSV is a free hobby mirror run by one person. This app follows its rules: one sync a day,
  only after `last-updated.txt` changes, a custom User-Agent, pauses between requests.
- Tournament data from [TopDeck.gg](https://topdeck.gg).
- Riftbound is not affiliated with this project. Card data comes from the community Riftcodex API.
