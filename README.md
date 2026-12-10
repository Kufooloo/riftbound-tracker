# Riftbound tracker

Collects Riftbound posts and card prices so sentiment and price moves can be compared over time.
Phase 1 collects the data; phase 2 tags posts with Claude, builds daily signals, shows a dashboard
and sends Discord alerts.

What runs today:

| Job | Source | Schedule |
| --- | --- | --- |
| `catalog` | [Riftcodex](https://riftcodex.com) card list, builds the alias dictionary | daily 05:10 |
| `prices` | TCGplayer prices via [TCGCSV](https://tcgcsv.com) (only when TCGCSV has updated) | checks every 2 h |
| `bluesky` | Bluesky `searchPosts` for each query in `BLUESKY_QUERIES` | every 30 min |
| `youtube` | YouTube Data API: new videos, stats, top comments | every 3 h |
| `decks` | Tournament standings and decklists from [TopDeck.gg](https://topdeck.gg) | every 6 h |
| `tag` | Claude tags untagged posts: which card/legend, stance, score, reason | every 30 min |
| `signals` | Rebuilds `signal_daily` for the last 60 days | every 3 h at :40 |
| `alerts` | Checks alert rules and posts new ones to Discord | every 3 h at :50 |

Every post is stored raw, and any card or legend names it contains are saved as candidate
mentions (`mention.method = 'alias'`). The tagger sends posts to Claude in batches of 25 with those
candidates plus the legend list, and saves confirmed mentions (`method = 'llm'`) with stance,
score (-1 to +1), reason and a reach weight from likes, reposts, views and followers.

## Phase 2: tagging, dashboard and alerts

1. **Claude API key.** Create one in the [Claude Console](https://platform.claude.com) and set
   `ANTHROPIC_API_KEY`. Set a monthly spend limit on it there. `LLM_DAILY_POST_LIMIT` (default 3,000)
   also caps how many posts are sent per 24 hours. Token use is logged in `llm_usage` and shown on the
   dashboard's "Alerts and health" view.
2. **Discord.** Server Settings, Integrations, Webhooks, New Webhook, Copy Webhook URL, then set
   `DISCORD_WEBHOOK_URL`. Check it with `rbt test-discord`.
3. **Dashboard.** Opens at `http://<server>:8501`. Set `DASHBOARD_URL` to that address so alerts link
   to the card page. Views: Movers, Card, Legends, Review (label posts to measure tagging accuracy,
   add aliases; non-English posts show Claude's English translation, or toggle "English posts only") and
   Alerts and health.
4. Rebuild: pull the latest code, then **Compose Up** (or `docker compose up -d --build`).

### Alert rules

| Rule | Fires when |
| --- | --- |
| Buzz spike | Weighted chatter is `ALERT_BUZZ_Z` (2.5) standard deviations above its 14-day baseline and the price is up less than 5% in 3 days |
| New tech | A card is in `ALERT_NEW_TECH_DECKS` (3) or more top decks this week and none last week |
| Dip watch | Price within 5% of its 30-day low while 7-day sentiment is +0.3 or higher over 3+ mentions |
| Sell watch | Price up `ALERT_SELL_PCT` (30%) or more in 7 days while chatter is below its baseline |
| Collector down | A collector has had no successful run for 24 hours |

Price rules skip cards under `ALERT_MIN_PRICE` ($1). The same rule for the same card isn't repeated
for `ALERT_COOLDOWN_DAYS` (3). Card alerts include a two-sentence note from Claude based on the top posts.

The Movers table is ranked by `alert_score = buzz z-score + 10 x (deck share change week over week)
- 10 x (7-day price change)`: high when chatter and play jump before the price moves.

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
  credit and link to TopDeck.gg wherever the data is shown (the dashboard sidebar has it),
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
rbt tag         tag untagged posts with Claude (also detects language and translates)
rbt translate   translate posts tagged before translation existed (--days 30)
rbt signals     rebuild daily signals
rbt alerts      check alert rules and send new alerts
rbt test-discord  send a test message to the Discord webhook
rbt run-once    run every collector once
rbt schedule    run everything on a schedule (the container default)
rbt status      row counts and the latest run of each job
```

## Database

Postgres 16 with TimescaleDB. Tables are in `db/init/001_schema.sql`: `entity`, `entity_alias`,
`tcg_product`, `price_snapshot`, `author`, `post`, `mention`, `deck_result`, `signal_daily`,
`collector_state`, `collector_run`, `llm_usage`, `alert_log` and `human_label`. Port `5433` on the server is open on your LAN for a SQL
client such as DBeaver; remove the `ports` line in `docker-compose.yml` if you don't want that.

## Development

```
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev,dashboard]'
RBT_TEST_DATABASE_URL=postgresql://user@localhost:5432/rbt_test pytest
```

Integration tests need an empty Postgres database and mock all HTTP calls; the Claude client is a fake.

## Not done yet

- X and Reddit: skipped by decision (X costs money, Reddit's public API is closing).
- Phase 3: lead-lag analysis, a trained model (LightGBM) and backtests, once there are 8 to 12 weeks of tagged history.

## Data source notes

- TCGCSV is a free hobby mirror run by one person. This app follows its rules: one sync a day,
  only after `last-updated.txt` changes, a custom User-Agent, pauses between requests.
- Tournament data from [TopDeck.gg](https://topdeck.gg).
- Riftbound is not affiliated with this project. Card data comes from the community Riftcodex API.
