# Rotation

**Live: https://rotation.ajetli.com**

Rotation is a music listening history and analytics tool. It works by pulling your listening history from Last.fm's API, allowing you to dive deeper into your listening history, trends and binges than most streaming services allow you to view. This requires you to sign up for an account on Last.fm and connect to your streaming services of choice. The application only starts tracking from when you sign up and connect, with the benefit being that there is a single common API to pull all listening data from. 

It works by pulling your scrobble history into a common PostgreSQL database, allowing it to answer questions about your streaks, discovery rate, listening hours, when you most listen, what genres you listen to, comparing it to someone else, and even some recommendations for what to play next. If you want to run it yourself or modify it, you will need your own Last.fm API key.

FastAPI + Postgres backend, one static HTML page as the frontend, served by the
same app.

![Overview](images/overview.png)

![Trends](images/trends.png)

![Taste](images/taste.png)


## Run it

Running Rotation locally needs Docker and a Last.fm API key (free, from
https://www.last.fm/api/account/create).

```
cp .env.example .env        # put your LASTFM_API_KEY in it
docker compose up --build
```

Then open http://localhost:8000 and type in a Last.fm username. The API docs are
at /docs.

First load kicks off a background sync. Scrobbles show up as they land, then
genres and track lengths fill in after. Recommendations are computed by the
maintenance pass, so they stay empty until it runs. To force one now:

```
docker compose exec app python -m app.sync_service
```

## Run it without Docker

Needs Postgres 18 running locally.

```
createdb lastfm && psql lastfm -f schema.sql
pip install -r requirements.txt
cp .env.example .env        # set LASTFM_API_KEY and DATABASE_URL
uvicorn app.main:app --reload
```

## What it does

Sync (`POST /sync/{user}`) pulls the full scrobble history in the background,
newest pages first, committing as it goes so the page has something to show
straight away. A second pass fills in track durations and artist genre tags.
Both are cached globally, so any given track or artist is only ever fetched
once. After that a thread wakes hourly to re-sync stale users, backfill anything
new, and rebuild recommendations.

Reads never wait on a sync. They return whatever is committed and let the
frontend poll `/sync/{user}/status` for progress.

On the first manual Load for a user each week, resetting Monday UTC,
`POST /sync/{user}` also fetches up to 25 of their latest Last.fm loved tracks.
Comparisons, background syncs, and `GET` reads do not refresh loved tracks.

Analytics endpoints, all under `/analytics/{user}`:

```
/totals                plays, artists, hours and first day for a range,
                       plus how many new artists you came back to (all time)
/habits                comebacks, growers, instant favorites and other patterns
/streaks               longest and current listening streak
/discovery             new artists per month
/loyalty               regulars: artists with 5+ plays over 2+ local days
/clock                 the listening heatmap: day, week or month x morning, afternoon or night
/genre-clock           genre breakdown of a typical Friday night, Sunday morning, etc
/summary               month by month digest
/hours                 plays and listening hours over time
/binges                albums you hammered in a week
/song-binges           same for tracks
/tag-shift             genre evolution over time
/genre                 your tracks in one genre
/artist                one artist's page: plays, rank, biggest day, chart run, genres
/scrobbles             searchable, paged play history
/highlights            top 20 most-played songs, artists and albums
/export.csv            download all stored scrobbles as CSV
/recommendations       artists to try, plus tracks, plus your seeds and blocks
/feedback              POST/DELETE "more like this" or "not interested" on an artist
/artists               every artist played in a range, with plays
/compatibility/{other} taste overlap with another user
```

`?days=` limits a request to a rolling window ending now, and 0 means all time.
`/totals`, `/highlights`, `/artists`, `/artist`, `/clock`, `/genre-clock`,
`/hours`, `/loyalty`, `/tag-shift`, `/binges` and `/song-binges` take
it. `/clock`, `/hours` and `/artist` also take
`?period=day|week|month`. `/artist` takes `?name=`. Anything that buckets
by date takes `?tz=`.

`/habits` always reads the whole history and leaves out any habit with no
examples.

`/highlights` returns up to 20 songs, artists and albums. `previous_rank` is
where each one stood in the equal-length window before, or null if it wasn't
played then. Rankings combine capitalization variants of names and keep songs and
albums from different artists separate. Albums with no recorded name are excluded.

On the page, each tab keeps its own dates: Overview opens on 30 days, Trends on 90
days, Taste on a year and Artists on all time. Plays, Habits and Compare always
cover the whole history. Clicking a song, a bar or a heatmap square opens Plays
with exactly the plays that were counted. `/scrobbles` accepts exact `artist`,
`track` and `album` filters plus `days`, `start` and `end` for these clicks, and
paging and sorting preserve them.

Download CSV on Plays exports every stored play, including repeat listens,
with `listened_at`, `title`, `artist` and `album`. It ignores search and date
filters. Timestamps use UTC; missing albums are blank. The UTF-8 file opens in
Excel and streams from PostgreSQL without loading the full history into memory.

`/feedback?artist=X&verdict=seed|block` tunes the recommender by hand. A block
drops the artist and excludes it from later rebuilds. A seed steers the list
toward similar artists and fills the shared 10-name similar-artist cache with
`artist.getSimilar`.

Search on Plays takes field terms: `artist:`, `track:`, `album:`, `year:`,
`month:`, `day:`, `date:`, `part:`, `hour:`, plus bare text. Hours use a 24 hour
clock and can be a range, like `hour:21-23`. Parts are `morning` (5 am to noon),
`afternoon` (noon to 8 pm) and `night` (8 pm to 5 am, counted toward the day it
started on). Quote values with spaces, like
`artist:"Tyler, the Creator"`. Anything it can't parse falls through to
free text instead of getting dropped.

## Recommendations

Each artist becomes a vector over genre tags weighted by TF-IDF, so rare tags
like shoegaze count for more than broad ones like rock. Your taste profile
blends recent listening and lifetime listening into one artist recommendation
list. Candidates rank by cosine similarity, adjusted for result variety, and
exclude artists you have already played or blocked. The top 20 get cached. If
you type a seed artist with no usable genre tags, the recommender falls back to
that artist's cached similar artists.

Tag-based candidates need stored genre tags, which are normally fetched only for
artists someone has played. To expand the pool, the app keeps a shared cache of
up to 10 similar artist names per artist from Last.fm and stores tags for new
names. Explicit seeds and recent favorites populate this cache even when a user
already has a full recommendation list.

Track recommendations skip the vector math because tags describe artists, not
songs. They run in SQL over cached top tracks to suggest unplayed songs by your
favorite artists, supplemented by repeat choices from other listeners, plus
entry points into each recommended artist.

Genre tags are user defined, so they can be misleading, messy and might get spammed.
Tags get stored raw and cleaned at read time in one view (`artist_tags_clean`): lowercase, map spelling
variants, drop junk like "seen live". The blocklist and alias tables are
hand curated, and editing them changes every result with no refetch.

## Layout

```
app/
  main.py            builds the app, mounts routers, starts the hourly loop
  db.py              Postgres connections
  lastfm.py          every outbound Last.fm call, nothing else touches it
  sync_service.py    when things run: staleness, locks, threads
  recommender.py     the vector math
  routers/           URLs and JSON
  queries/           SQL
  static/index.html  the frontend
  static/fonts/      Rokkitt and Barlow Semi Condensed (open licenses included)
schema.sql           tables, indexes, views, curation seed rows
```

Dependencies point one way. Routers call queries and sync_service, queries only
touch a cursor, lastfm.py is the only thing talking to the outside.

## Tests

```
pytest                  # everything (needs Postgres)
pytest -m "not db"      # just the pure-function tests (needs nothing)
```

Most of the suite is SQL tests against a real Postgres, because that's where the
bugs have actually been: artist name casing, UTC vs local day boundaries, and
paged counts disagreeing with the rows they count.

They connect the same way `psql` does, so host, port and user come from `PGHOST`
/ `PGPORT` / `PGUSER` and libpq's defaults. If `psql` works in your shell,
`pytest` works. To point somewhere else, set `TEST_ADMIN_URL`:

```
TEST_ADMIN_URL=postgresql://postgres:postgres@localhost:5432/postgres pytest
```

The tests create and drop their own `lastfm_test` database and can never touch
`lastfm`, whatever they're pointed at. With no server reachable they fail rather
than skip, and tell you the three ways to fix it; `-m "not db"` is the supported
way to run without one.

Also covered: every heatmap cell's count equals the rows its drill-down filter
returns, re-running a sync inserts nothing twice, unknown users get a 404 rather
than a 500, and malformed search terms never reach a SQL cast.

CI runs the whole thing on every push against a Postgres service container.

## Notes

Times are stored in UTC, but every day, week and month bucket is the listener's,
not the server's. The browser sends its timezone and Postgres resolves DST per
play, because a play at 03:30 UTC belongs to the previous day in New York, and a
9pm play on the 31st belongs to that month and not the next one.

Roughly 14% of tracks come back from Last.fm with no duration, so listening
hours is a slight undercount.

Usernames are trimmed and lowercased before database lookups and inserts, so
different casing uses the same user. The `users` table rejects capitals.

`schema.sql` only runs when a database is created, and deploys never touch the
database. If you change the schema, apply the same change by hand to any database
that already exists, before you deploy the code that needs it.

Powered by AudioScrobbler. Artist, album and track names link back to Last.fm.
