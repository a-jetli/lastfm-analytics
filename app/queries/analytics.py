"""sql for the insight endpoints, the read side.

one function per feature: take a cursor and params, run one query, return rows.
no http here; routers/analytics.py serves them as json. three rules hold
throughout:

- days, weeks and months are the listener's own. a bare listened_at::date
  resolves in the session timezone, so a 9pm play would land on tomorrow.
- artists are matched on lower(artist_name), because Last.fm scrobbles the same
  one under mixed casing. the most played spelling is the one shown.
- genres come from the artist_tags_clean view, so the blocklist, alias and case
  rules live in one place and never need a refetch to change.
"""

import calendar
import re
from datetime import date, datetime

from app import recommender  # reuse the cosine function for taste compatibility
from app.queries.sync import get_user  # noqa: F401  re-exported for the router

_PERIODS = ("day", "week", "month")


def _period(value: str) -> str:
    """whitelist a bucket name, so a junk ?period= falls back rather than 500s."""
    return value if value in _PERIODS else "month"


def _local(bucket: str, col: str = "listened_at") -> str:
    """sql for the local day, week or month `col` falls in. `bucket` goes into
    the query as text, so it must be one of _PERIODS."""
    return f"date_trunc('{bucket}', {col} AT TIME ZONE %(tz)s)::date"


# the clocks group by these and the scrobble filter matches on them, so a cell's
# count always equals the rows a click returns
_HOUR = "EXTRACT(HOUR FROM listened_at AT TIME ZONE %(tz)s)::int"
_WEEKDAY = "EXTRACT(DOW FROM listened_at AT TIME ZONE %(tz)s)::int"
# morning is 5 am to noon, afternoon noon to 8 pm, night 8 pm to 5 am
PART_NAMES = ["morning", "afternoon", "night"]
_PART_OF_DAY = f"(CASE WHEN {_HOUR} BETWEEN 5 AND 11 THEN 0 WHEN {_HOUR} BETWEEN 12 AND 19 THEN 1 ELSE 2 END)"
# whenever plays are split into those parts, the day turns over at 5 am, so a
# 1 am play belongs to the night before and friday night stays in one piece
_FROM_5AM = "(listened_at AT TIME ZONE %(tz)s - INTERVAL '5 hours')"
_WEEKDAY_FROM_5AM = f"EXTRACT(DOW FROM {_FROM_5AM})::int"


def _from_5am(bucket: str) -> str:
    """_local, for days that turn over at 5 am."""
    return f"date_trunc('{bucket}', {_FROM_5AM})::date"


# the range picker: a rolling window from now(), not calendar periods. "last 30
# days" means 30 days, not this month so far. null days is all time.
_RECENT = "(%(days)s::int IS NULL OR listened_at >= now() - make_interval(days => %(days)s))"
_MINE = f"user_id = %(user_id)s AND {_RECENT}"

_WITH_LENGTH = "LEFT JOIN track_durations USING (artist_name, track_name)"
# a play whose track has no stored length counts as a play and adds 0 hours
_HOURS = "ROUND(SUM(COALESCE(duration_ms, 0)) / 3600000.0, 1)"


def fold(col: str) -> str:
    """case-insensitive key. byte order, because sorting by dictionary rules is
    several times slower and a key only has to group equal names."""
    return f'lower({col}) COLLATE "C"'


def artists_sql(where: str) -> str:
    """plays per (user, artist), folded on casing. counting per spelling first
    leaves the slow text work to thousands of rows instead of every play."""
    return f"""
        SELECT user_id, {fold("artist_name")} AS akey,
               (array_agg(artist_name ORDER BY n DESC, artist_name))[1] AS artist_name,
               SUM(n) AS plays, MAX(latest) AS latest
        FROM (
            SELECT user_id, artist_name, COUNT(*)::int AS n, MAX(listened_at) AS latest
            FROM scrobbles s WHERE {where} GROUP BY user_id, artist_name
        ) s
        GROUP BY user_id, akey"""


ARTISTS_CTE = f"artists AS ({artists_sql(_MINE)})"
DAILY_CTE = f"""daily AS (
        SELECT {fold("artist_name")} AS akey, {_local("day")} AS day, COUNT(*)::int AS plays
        FROM scrobbles WHERE {_MINE} GROUP BY 1, 2
    )"""


def _primary_tag_cte(users: str = "%(user_id)s") -> str:
    """each artist's strongest cleaned tag, their primary genre, for the artists
    these users play in the range."""
    return f"""primary_tag AS (
        SELECT DISTINCT ON (artist_name) artist_name, tag FROM artist_tags_clean
        WHERE artist_name = ANY(ARRAY(
            SELECT DISTINCT artist_name FROM scrobbles WHERE user_id IN ({users}) AND {_RECENT}))
        ORDER BY artist_name, weight DESC, tag
    )"""


def _rows(cur, sql: str, user_id: int, tz: str = "UTC", days: int | None = None, **params) -> list:
    cur.execute(sql, {"user_id": user_id, "tz": tz, "days": days or None, **params})
    return cur.fetchall()


def _runs_sql(where: str) -> str:
    """runs of consecutive listening days, the gaps-and-islands pattern: day
    minus row number stays constant while days are consecutive."""
    return f"""
        SELECT MIN(day) AS start_day, MAX(day) AS end_day, COUNT(*) AS length_days
        FROM (
            SELECT day, day - (ROW_NUMBER() OVER (ORDER BY day))::int AS run
            FROM (SELECT DISTINCT {_local("day")} AS day FROM scrobbles WHERE {where}) days
        ) numbered
        GROUP BY run"""


def get_streaks(cur, user_id: int, tz: str = "UTC"):
    return _rows(cur, _runs_sql(_MINE) + " ORDER BY length_days DESC, start_day DESC", user_id, tz)


# new artists per month, counted in the month you first heard them
_DISCOVERY = f"""
    SELECT {_local("month", "first_play")} AS month, COUNT(*) AS new_artists
    FROM (
        SELECT MIN(listened_at) AS first_play
        FROM scrobbles WHERE user_id = %(user_id)s GROUP BY lower(artist_name)
    ) firsts
    GROUP BY 1"""


def get_discovery(cur, user_id: int, tz: str = "UTC"):
    return _rows(cur, _DISCOVERY + " ORDER BY 1", user_id, tz)


def get_loyalty(cur, user_id: int, tz: str = "UTC", days: int | None = None):
    """active_days over days since you first heard them. near 1.0 is still in
    rotation, near 0 is played a lot once then dropped.

    requires at least 5 plays across at least 2 distinct local days in the
    selected range, so a one-day binge (including on the latest play day) does
    not qualify. the denominator runs to the user's most recent play in range,
    and rows rank by the unrounded share while returning loyalty to 2 decimals.
    """
    return _rows(
        cur,
        f"""
        WITH {ARTISTS_CTE}, {DAILY_CTE},
        regulars AS (
            SELECT a.artist_name, a.plays, COUNT(*) AS active_days,
                   (SELECT MAX(day) FROM daily) - MIN(d.day) + 1 AS days_since_first_play
            FROM artists a JOIN daily d USING (akey)
            WHERE a.plays >= 5
            GROUP BY a.artist_name, a.plays
            HAVING COUNT(*) >= 2
        )
        SELECT *, ROUND(active_days::numeric / days_since_first_play, 2) AS loyalty
        FROM regulars
        ORDER BY active_days::numeric / days_since_first_play DESC, plays DESC, artist_name
        """,
        user_id, tz, days,
    )


def get_totals(cur, user_id: int, days: int | None = None, tz: str = "UTC") -> dict:
    """plays, artists, hours and first day for a range. `compared` says whether
    the range before it has any plays, so the charts know if movement means
    anything. all time also says how many new artists were `tried`, and how many
    of those were `kept`."""
    totals = _rows(
        cur,
        f"""
        WITH spelled AS (
            SELECT artist_name, COUNT(*)::int AS n, SUM(COALESCE(duration_ms, 0)) AS duration_ms,
                   MIN(listened_at) AS first_play
            FROM scrobbles {_WITH_LENGTH}
            WHERE {_MINE} GROUP BY artist_name
        )
        SELECT COALESCE(SUM(n), 0) AS plays,
               COUNT(DISTINCT {fold("artist_name")}) AS artists,
               COALESCE({_HOURS}, 0) AS hours,
               {_local("day", "MIN(first_play)")} AS first_day,
               EXISTS (
                   SELECT 1 FROM scrobbles WHERE user_id = %(user_id)s
                     AND listened_at >= now() - make_interval(days => 2 * %(days)s::int)
                     AND listened_at <  now() - make_interval(days => %(days)s::int)
               ) AS compared
        FROM spelled
        """,
        user_id, tz, days,
    )[0]
    return totals if days else {**totals, **_new_artists_kept(cur, user_id, tz)}


def _new_artists_kept(cur, user_id: int, tz: str) -> dict:
    """tried: new artists whose first 30 days are over. kept: the ones played
    again on a later day inside those 30.

    skips artists first heard in the account's own first 30 days, because old
    favorites all look new then. the 30 days are over once a sync has passed
    them, so an account that stopped syncing doesn't count silence as a no."""
    synced = _local("day", """COALESCE(last_synced_at, (
                SELECT MAX(listened_at) FROM scrobbles WHERE user_id = %(user_id)s))""")
    return _rows(
        cur,
        f"""
        WITH {DAILY_CTE},
        tried AS (
            SELECT akey, MIN(day) AS first_day FROM daily GROUP BY akey
            HAVING MIN(day) >= (SELECT MIN(day) FROM daily) + 30
               AND MIN(day) + 30 < (SELECT {synced} FROM users WHERE id = %(user_id)s)
        )
        SELECT (SELECT COUNT(*) FROM tried) AS tried, COUNT(DISTINCT akey) AS kept
        FROM tried JOIN daily USING (akey)
        WHERE day > first_day AND day <= first_day + 30
        """,
        user_id, tz,
    )[0]


def get_highlights(cur, user_id: int, days: int | None = None):
    """the top 20 songs, artists and albums in a range. previous_rank is where
    the row stood in the equal-length range before it, null if it was not played
    then or the range is all time."""
    result = {}
    for kind, columns in (
        ("tracks", ["artist_name", "track_name"]),
        ("artists", ["artist_name"]),
        ("albums", ["artist_name", "album_name"]),
    ):
        names, keys = ", ".join(columns), ", ".join(fold(col) for col in columns)
        spellings = ", ".join(
            f"(array_agg({col} ORDER BY n DESC, {col}))[1] AS {col}" for col in columns
        )
        result[kind] = _rows(
            cur,
            f"""
            WITH plays AS (
                SELECT {names}, listened_at, {_RECENT} AS current
                FROM scrobbles
                WHERE user_id = %(user_id)s
                  AND (%(days)s::int IS NULL
                       OR listened_at >= now() - make_interval(days => 2 * %(days)s))
                  {"AND trim(album_name) <> ''" if kind == "albums" else ""}
            ),
            spelled AS (
                SELECT {names},
                       COUNT(*) FILTER (WHERE current)::int AS n,
                       MAX(listened_at) FILTER (WHERE current) AS latest,
                       COUNT(*) FILTER (WHERE NOT current)::int AS n_before,
                       MAX(listened_at) FILTER (WHERE NOT current) AS latest_before
                FROM plays GROUP BY {names}
            ),
            ranked AS (
                SELECT {spellings}, SUM(n) AS plays, SUM(n_before) AS plays_before,
                       ROW_NUMBER() OVER (
                           ORDER BY SUM(n) DESC, MAX(latest) DESC NULLS LAST, {keys}) AS rank,
                       ROW_NUMBER() OVER (
                           ORDER BY SUM(n_before) DESC, MAX(latest_before) DESC NULLS LAST, {keys}
                       ) AS rank_before
                FROM spelled GROUP BY {keys}
            )
            SELECT {names}, plays,
                   CASE WHEN plays_before > 0 THEN rank_before END AS previous_rank
            FROM ranked WHERE plays > 0
            ORDER BY rank LIMIT 20
            """,
            user_id, days=days,
        )
    return result


def export_scrobbles(cur, user_id: int):
    """Postgres writes the complete play history as CSV without loading it all."""
    return cur.copy(
        """COPY (
            SELECT to_char(listened_at AT TIME ZONE 'UTC',
                           'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS listened_at,
                   track_name AS title, artist_name AS artist, album_name AS album
            FROM scrobbles WHERE user_id = %s
            ORDER BY listened_at, id
        ) TO STDOUT WITH (FORMAT CSV, HEADER TRUE, ENCODING 'UTF8')""",
        (user_id,),
    )


def get_listening_clock(cur, user_id: int, tz: str = "UTC", days: int | None = 365,
                        period: str = "day"):
    """plays per (period start, part of day) over the last `days` days. `part` is
    an index into PART_NAMES. a part: search from 5 am on the start date to 5 am
    on the next one gives back a cell's plays. only non-empty pairs come back and
    the caller fills the gaps."""
    return _rows(
        cur,
        f"""
        SELECT {_from_5am(_period(period))} AS start, {_PART_OF_DAY} AS part, COUNT(*) AS plays
        FROM scrobbles WHERE {_MINE}
        GROUP BY 1, 2
        ORDER BY 1, 2
        """,
        user_id, tz, days,
    )


def get_genre_clock(cur, user_id: int, tz: str = "UTC", days: int | None = None):
    """plays per (weekday, part, primary tag). weekday 0 is sunday, part is an
    index into PART_NAMES. an aggregate week, because per-date tag cells would
    be too sparse to read."""
    return _rows(
        cur,
        f"""
        WITH {_primary_tag_cte()}
        SELECT {_WEEKDAY_FROM_5AM} AS weekday, {_PART_OF_DAY} AS part, tag, COUNT(*) AS plays
        FROM scrobbles JOIN primary_tag USING (artist_name)
        WHERE {_MINE}
        GROUP BY 1, 2, 3
        ORDER BY 1, 2, plays DESC, tag
        """,
        user_id, tz, days,
    )


def get_binges(cur, user_id: int, min_plays: int, days: int | None = None, tz: str = "UTC",
               column: str = "album_name", limit: int | None = None):
    """albums played heavily in a short burst. album-less plays are excluded.

    each play counts its album's plays in the trailing 7 days, and the peak is
    the burst size. that 7-day window is what binge means and is fixed, while
    `days` is the range picker and limits which plays count at all. week_start
    is the local day the biggest burst began."""
    return _rows(
        cur,
        f"""
        WITH enough AS (  -- a burst can't be bigger than the total
            SELECT artist_name, {column}, ROW_NUMBER() OVER () AS item FROM scrobbles
            WHERE {_MINE} AND {column} <> ''
            GROUP BY 1, 2 HAVING COUNT(*) >= %(min_plays)s
        ),
        counted AS (
            SELECT artist_name, {column}, listened_at, item,
                   COUNT(*) OVER burst AS peak_plays,
                   FIRST_VALUE(listened_at) OVER burst AS began
            FROM scrobbles JOIN enough USING (artist_name, {column})
            WHERE {_MINE}
            WINDOW burst AS (
                PARTITION BY item ORDER BY listened_at
                RANGE BETWEEN INTERVAL '7 days' PRECEDING AND CURRENT ROW
            )
        ),
        peaks AS (
            SELECT DISTINCT ON (item)
                   artist_name, {column}, peak_plays, {_local("day", "began")} AS week_start
            FROM counted ORDER BY item, peak_plays DESC, listened_at DESC
        )
        SELECT * FROM peaks WHERE peak_plays >= %(min_plays)s
        ORDER BY peak_plays DESC, week_start DESC, artist_name, {column}
        LIMIT %(limit)s
        """,
        user_id, tz, days, min_plays=min_plays, limit=limit,
    )


def get_song_binges(cur, user_id: int, min_plays: int, days: int | None = None, tz: str = "UTC"):
    """the song-level twin of get_binges."""
    return get_binges(cur, user_id, min_plays, days, tz, column="track_name", limit=25)


def get_tag_shift(cur, user_id: int, period: str = "month", tz: str = "UTC",
                  days: int | None = None):
    """tag mix over time: one row per (period, tag) with plays and pct_of_period.

    `period` is month or week (iso, monday start). each play maps to its artist's
    primary tag, so a period's percentages sum to ~100 of the TAGGED plays.
    untagged artists are simply absent. the Genres panel sums these rows."""
    start = _local("week" if period == "week" else "month")
    return _rows(
        cur,
        f"""
        WITH {_primary_tag_cte()}
        SELECT {start} AS period_start, tag, COUNT(*) AS plays,
               ROUND(100.0 * COUNT(*) / SUM(COUNT(*)) OVER (PARTITION BY {start}), 1)
                   AS pct_of_period
        FROM scrobbles JOIN primary_tag USING (artist_name)
        WHERE {_MINE}
        GROUP BY 1, 2
        ORDER BY 1, plays DESC, tag
        """,
        user_id, tz, days,
    )


def get_listening_time(cur, user_id: int, period: str = "month", tz: str = "UTC",
                       days: int | None = None):
    """plays and hours per period. `month` is the period's first day, whatever
    the period."""
    return _rows(
        cur,
        f"""
        SELECT {_local(_period(period))} AS month, COUNT(*) AS plays, {_HOURS} AS hours
        FROM scrobbles {_WITH_LENGTH}
        WHERE {_MINE}
        GROUP BY 1
        ORDER BY 1
        """,
        user_id, tz, days,
    )


def get_monthly_summary(cur, user_id: int, tz: str = "UTC"):
    """one row per month: plays, new_artists, hours, and top_genre, which is null
    until that month has a tagged artist."""
    return _rows(
        cur,
        f"""
        WITH {_primary_tag_cte()},
        monthly AS (
            SELECT {_local("month")} AS month, COUNT(*) AS plays, {_HOURS} AS hours
            FROM scrobbles {_WITH_LENGTH} WHERE {_MINE} GROUP BY 1
        ),
        discovered AS ({_DISCOVERY}),
        genres AS (
            SELECT DISTINCT ON (month) month, tag AS top_genre
            FROM (
                SELECT {_local("month")} AS month, artist_name, COUNT(*)::int AS n
                FROM scrobbles WHERE {_MINE} GROUP BY 1, 2
            ) s JOIN primary_tag USING (artist_name)
            GROUP BY month, tag
            ORDER BY month, SUM(n) DESC, tag
        )
        SELECT month, plays, COALESCE(new_artists, 0) AS new_artists, hours, top_genre
        FROM monthly LEFT JOIN discovered USING (month) LEFT JOIN genres USING (month)
        ORDER BY month
        """,
        user_id, tz,
    )


def get_artists(cur, user_id: int, days: int | None = None):
    """every artist played in a range with their plays, most played first."""
    return _rows(
        cur,
        f"""WITH {ARTISTS_CTE}
            SELECT artist_name, plays FROM artists ORDER BY plays DESC, latest DESC, akey""",
        user_id, days=days,
    )


# an artist's place only counts as a chart position inside this many
_CHART_SIZE = 10


def get_artist_detail(cur, user_id: int, name: str, tz: str = "UTC",
                      days: int | None = None, period: str = "month") -> dict:
    """everything on an artist's page, matched case-insensitively.

    plays, rank, your_tracks, biggest_day, longest_run and series cover the
    range. first_play and months_running are lifetime facts, and tags and
    top_tracks describe the artist rather than the listener. chart_run is their
    position in each period's top 10, for the periods they made it."""
    # looking the spellings up once lets everything below use the index
    spellings = [r["artist_name"] for r in _rows(
        cur,
        """SELECT DISTINCT artist_name FROM scrobbles
           WHERE user_id = %(user_id)s AND lower(artist_name) = lower(%(name)s)""",
        user_id, name=name)]

    def rows(sql: str) -> list:
        return _rows(cur, sql, user_id, tz, days, name=name, spellings=spellings)

    ever = "user_id = %(user_id)s AND artist_name = ANY(%(spellings)s)"
    in_range = f"{ever} AND {_RECENT}"

    result = {"name": name, "plays": 0, "rank": None}
    for row in rows(f"""
        WITH {ARTISTS_CTE},
        ranked AS (
            SELECT akey, artist_name, plays,
                   ROW_NUMBER() OVER (ORDER BY plays DESC, latest DESC, akey) AS rank
            FROM artists
        )
        SELECT artist_name AS name, plays, rank FROM ranked WHERE akey = lower(%(name)s)
        """):
        result = dict(row)

    result["first_play"] = next(iter(rows(
        f"""SELECT {_local("day")} AS day, track_name FROM scrobbles
            WHERE {ever} ORDER BY listened_at LIMIT 1""")), None)

    result["biggest_day"] = next(iter(rows(
        f"""
        SELECT {_local("day")} AS day,
               SUM(COUNT(*)) OVER (PARTITION BY {_local("day")})::bigint AS plays,
               mode() WITHIN GROUP (ORDER BY track_name) AS track_name,
               COUNT(*) AS track_plays
        FROM scrobbles WHERE {in_range}
        GROUP BY 1, lower(track_name)
        ORDER BY plays DESC, day DESC, track_plays DESC, lower(track_name) LIMIT 1
        """)), None)

    result.update(rows(
        f"""SELECT COALESCE(SUM(length_days), 0)::int AS active_days,
                   COALESCE(MAX(length_days), 0) AS longest_run
            FROM ({_runs_sql(in_range)}) runs""")[0])

    # months in a row up to last month, since this one is not over
    this_month = _local("month", "now()")
    result.update(rows(
        f"""
        SELECT COUNT(*) AS months_running FROM (
            SELECT month, ROW_NUMBER() OVER (ORDER BY month DESC) AS n
            FROM (SELECT DISTINCT {_local("month")} AS month FROM scrobbles WHERE {ever}) months
            WHERE month < {this_month}
        ) back
        WHERE month = ({this_month} - make_interval(months => n::int))::date
        """)[0])

    result["your_tracks"] = rows(
        f"""
        SELECT mode() WITHIN GROUP (ORDER BY track_name) AS track_name, COUNT(*) AS plays
        FROM scrobbles WHERE {in_range}
        GROUP BY lower(track_name)
        ORDER BY plays DESC, MAX(listened_at) DESC, lower(track_name) LIMIT 10
        """)
    result["series"] = rows(
        f"""SELECT {_local(_period(period))} AS start, COUNT(*) AS plays
            FROM scrobbles WHERE {in_range} GROUP BY 1 ORDER BY 1""")

    # a daily chart would be noise, so a short range still charts by the week
    result["chart_period"] = "week" if _period(period) == "day" else _period(period)
    result["chart_run"] = rows(
        f"""
        WITH charted AS (
            SELECT {_local(result["chart_period"])} AS start, lower(artist_name) AS akey,
                   COUNT(*) AS plays, MAX(listened_at) AS latest
            FROM scrobbles WHERE {_MINE} GROUP BY 1, 2
        ),
        ranked AS (
            SELECT start, akey, ROW_NUMBER() OVER (
                       PARTITION BY start ORDER BY plays DESC, latest DESC, akey) AS rank
            FROM charted
            WHERE start IN (SELECT start FROM charted WHERE akey = lower(%(name)s))
        )
        SELECT start, rank FROM ranked
        WHERE akey = lower(%(name)s) AND rank <= {_CHART_SIZE}
        ORDER BY start
        """)

    # both casings of an artist can carry tag and track rows, so fold those too
    result["tags"] = rows(
        """SELECT tag, MAX(weight) AS weight FROM artist_tags_clean
           WHERE lower(artist_name) = lower(%(name)s)
           GROUP BY tag ORDER BY weight DESC, tag LIMIT 8""")
    result["top_tracks"] = [r["track_name"] for r in rows(
        """SELECT track_name FROM artist_top_tracks
           WHERE lower(artist_name) = lower(%(name)s) AND track_name <> ''
           GROUP BY track_name ORDER BY MIN(rank) LIMIT 8""")]
    return result


# columns the history table may sort by. whitelisted so `sort` can be safely
# interpolated into ORDER BY, since a bound param cannot name a column.
_SCROBBLE_SORT_COLS = {"listened_at", "artist_name", "track_name", "album_name"}

# one search term: an optional `field:` prefix, then a "quoted value" (artist
# names have spaces) or a bare run of non-space characters. not shlex on
# purpose: shlex raises on an unbalanced apostrophe, and "Guns N' Roses" is a
# real artist someone will type.
_TERM_RE = re.compile(r'(?:(\w+):)?(?:"([^"]*)"|(\S+))')

# fields that filter one text column. the values are column names, only looked
# up here and never taken from user input, so interpolating them is safe.
_SEARCH_TEXT_FIELDS = {"artist": "artist_name", "track": "track_name",
                       "album": "album_name"}

# month:january, month:jan, month:1 and month:01 all mean the same thing
_MONTH_NUMBERS = {
    name: n for n in range(1, 13)
    for name in (calendar.month_name[n].lower(), calendar.month_abbr[n].lower(), str(n), f"{n:02d}")
}

# day:friday and day:fri map to postgres DOW. calendar counts monday as 0 and
# postgres counts sunday as 0, hence the shift.
_DAY_NUMBERS = {name.lower(): (n + 1) % 7 for n, name in enumerate(calendar.day_name)}
_DAY_NUMBERS.update({a.lower(): (n + 1) % 7 for n, a in enumerate(calendar.day_abbr)})

# hour:21 or hour:21-23, both ends included. hour:22-2 wraps past midnight.
_HOURS_RE = re.compile(r"(\d{1,2})(?:-(\d{1,2}))?")


def _parse_hours(value: str) -> list[int]:
    """the hours a term covers, or [] when it is not a valid hour range."""
    match = _HOURS_RE.fullmatch(value)
    if not match:
        return []
    first = int(match[1])
    last = int(match[2]) if match[2] else first
    if first > 23 or last > 23:
        return []
    return [(first + n) % 24 for n in range((last - first) % 24 + 1)]


# part:morning and so on map to the parts both heatmaps draw
_PART_NUMBERS = {name: n for n, name in enumerate(PART_NAMES)}

def _is_iso_date(value: str) -> bool:
    """date:2026-07-15, one calendar day. validated here rather than left to
    postgres, where an impossible date like 2026-02-31 raises on the cast and
    turns a typo into a 500. every other field falls back to text."""
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def parse_search(text: str | None) -> dict:
    """split the search box into structured filters, e.g.

        artist:Logic year:2026 month:january bohemian

    -> {"artist": ["Logic"], "years": [2026], "months": [1], "free": ["bohemian"]}

    fields: artist:, track:, album:, year:, month:, date: (iso), day:, part:, hour:.

    a term whose field is unknown, or whose value does not parse as a year or
    month, falls through to free text rather than being dropped, because typing
    a colon should not silently delete part of the query. free terms match
    artist or track, so searching a song title works.
    """
    found: dict = {"artist": [], "track": [], "album": [], "years": [], "months": [],
                   "dates": [], "days": [], "parts": [], "hours": [], "free": []}
    for field, quoted, bare in _TERM_RE.findall(text or ""):
        value = quoted or bare
        if not value:
            continue
        key, low = field.lower(), value.lower()
        if key in _SEARCH_TEXT_FIELDS:
            found[key].append(value)
        elif key == "year" and re.fullmatch(r"[1-9]\d{3}", value, re.ASCII):
            found["years"].append(int(value))
        elif key == "month" and low in _MONTH_NUMBERS:
            found["months"].append(_MONTH_NUMBERS[low])
        elif key == "date" and _is_iso_date(value):
            found["dates"].append(value)
        elif key == "day" and low in _DAY_NUMBERS:
            found["days"].append(_DAY_NUMBERS[low])
        elif key == "part" and low in _PART_NUMBERS:
            found["parts"].append(_PART_NUMBERS[low])
        elif key == "hour" and _parse_hours(value):
            found["hours"] += _parse_hours(value)
        else:
            # unknown field or unparseable value, so search the text as typed
            found["free"].append(f"{field}:{value}" if field else value)
    return found


def _scrobble_filters(user_id: int, search: str | None, start, end,
                      tz: str = "UTC", *, artist: str | None = None,
                      track: str | None = None, album: str | None = None,
                      days: int | None = None) -> tuple[str, dict]:
    """shared where clause for the history table, as (sql, params).

    the page query and the count both use this, so "of 1,204" can never disagree
    with the rows under it."""
    params: dict = {"user_id": user_id, "tz": tz, "days": days or None}

    def bind(value) -> str:
        params[f"p{len(params)}"] = value
        return f"%(p{len(params) - 1})s"

    conds = [_MINE]
    f = parse_search(search)
    # Ranking clicks match whole names with the same casing rules as highlights.
    for field, value in (("artist", artist), ("track", track), ("album", album)):
        column = _SEARCH_TEXT_FIELDS[field]
        if value is not None:
            conds.append(f"lower({column}) = lower({bind(value)})")
        # and-ed, so `artist:radiohead artist:thom` narrows rather than widens
        conds += [f"{column} ILIKE {bind(f'%{term}%')}" for term in f[field]]

    if f["years"]:
        # a date range rather than EXTRACT(YEAR ...) keeps the
        # (user_id, listened_at) index usable. several years widen the match.
        spans = [
            f"(listened_at >= {new_year}::timestamp AT TIME ZONE %(tz)s AND listened_at"
            f" < ({new_year}::timestamp + INTERVAL '1 year') AT TIME ZONE %(tz)s)"
            for new_year in (bind(date(year, 1, 1)) for year in f["years"])
        ]
        conds.append(f"({' OR '.join(spans)})")

    # with a part of the day, day:friday part:night has to run past midnight
    day, weekday = (_from_5am("day"), _WEEKDAY_FROM_5AM) if f["parts"] else (_local("day"), _WEEKDAY)
    for key, column in (
        ("months", "EXTRACT(MONTH FROM listened_at AT TIME ZONE %(tz)s)::int"),
        ("dates", day), ("days", weekday), ("parts", _PART_OF_DAY), ("hours", _HOUR),
    ):
        if f[key]:
            conds.append(f"{column} = ANY({bind(f[key])}{'::date[]' if key == 'dates' else ''})")

    for term in f["free"]:
        like = bind(f"%{term}%")
        conds.append(f"(artist_name ILIKE {like} OR track_name ILIKE {like})")

    # a chart drill-down [start, end). naive bounds resolve in the listener's
    # timezone, aware ones are left alone.
    for op, bound in ((">=", start), ("<", end)):
        if bound:
            local = "::timestamp AT TIME ZONE %(tz)s" if _is_naive(bound) else ""
            conds.append(f"listened_at {op} {bind(bound)}{local}")
    return " AND ".join(conds), params


def _is_naive(bound: str | date) -> bool:
    try:
        parsed = datetime.fromisoformat(bound.strip()) if isinstance(bound, str) else bound
    except ValueError:
        return False
    return getattr(parsed, "tzinfo", None) is None


def get_scrobbles(cur, user_id: int, search: str | None, limit: int, offset: int,
                  sort: str = "listened_at", direction: str = "desc",
                  start=None, end=None, tz: str = "UTC", **exact):
    """a page of a user's scrobbles.

    `search` takes field terms plus bare text, see parse_search. `start`/`end`
    restrict to [start, end), which is how a clicked week drills in. `exact` is
    artist, track, album and days. sort and direction order the whole filtered
    history so paging stays consistent, and both are whitelisted."""
    sort = sort if sort in _SCROBBLE_SORT_COLS else "listened_at"
    direction = "ASC" if str(direction).lower() == "asc" else "DESC"
    tiebreak = "" if sort == "listened_at" else ", listened_at DESC"
    where, params = _scrobble_filters(user_id, search, start, end, tz, **exact)
    cur.execute(
        f"""
        SELECT artist_name, track_name, album_name, listened_at
        FROM scrobbles WHERE {where}
        ORDER BY {sort} {direction}{tiebreak}
        LIMIT %(limit)s OFFSET %(offset)s
        """,
        {**params, "limit": limit, "offset": offset},
    )
    return cur.fetchall()


def count_scrobbles(cur, user_id: int, search: str | None, start=None, end=None,
                    tz: str = "UTC", **exact) -> int:
    """the total matching the same filters get_scrobbles pages through, so the
    table can say "1-50 of 1,204" rather than infer the end from a short page."""
    where, params = _scrobble_filters(user_id, search, start, end, tz, **exact)
    cur.execute(f"SELECT COUNT(*) AS total FROM scrobbles WHERE {where}", params)
    return cur.fetchone()["total"]


def get_genre_tracks(cur, user_id: int, tag: str):
    """the user's tracks whose artist's primary genre is `tag`, most played
    first. backs the genre drill-down."""
    return _rows(
        cur,
        f"""
        WITH {_primary_tag_cte()}
        SELECT artist_name, track_name, COUNT(*) AS plays
        FROM scrobbles JOIN primary_tag USING (artist_name)
        WHERE user_id = %(user_id)s AND tag = %(tag)s
        GROUP BY artist_name, track_name
        ORDER BY plays DESC, track_name, artist_name
        LIMIT 60
        """,
        user_id, tag=tag,
    )


def get_compatibility(cur, a_id: int, b_id: int) -> dict:
    """taste compatibility between two users:

      score          0-100 cosine of their primary-tag play vectors
      shared_artists artists both play, with each user's counts
      shared_tags    genres both listen to, with each user's share
      divergent_tags genres where their shares differ most
    """
    # both users in one pass. filtering per side rather than grouping by user
    # keeps comparing someone with themselves right.
    both = "%(user_id)s, %(other_id)s"
    played = f"""played AS (
            SELECT artist_name,
                   COUNT(*) FILTER (WHERE user_id = %(user_id)s)::int AS a_plays,
                   COUNT(*) FILTER (WHERE user_id = %(other_id)s)::int AS b_plays
            FROM scrobbles WHERE user_id IN ({both}) GROUP BY artist_name
        )"""
    tags = _rows(
        cur,
        f"""
        WITH {_primary_tag_cte(both)}, {played}
        SELECT tag, SUM(a_plays) AS a_plays, SUM(b_plays) AS b_plays
        FROM played JOIN primary_tag USING (artist_name)
        GROUP BY tag ORDER BY tag
        """,
        a_id, other_id=b_id,
    )
    a_plays, b_plays = ({t["tag"]: float(t[side]) for t in tags} for side in ("a_plays", "b_plays"))

    # each tag as a percent of that user's tagged plays. "or 1" is for someone
    # with no tagged plays, who gets 0%.
    total_a, total_b = sum(a_plays.values()) or 1, sum(b_plays.values()) or 1
    shares = []
    for tag in a_plays:
        a_pct, b_pct = round(100 * a_plays[tag] / total_a, 1), round(100 * b_plays[tag] / total_b, 1)
        shares.append({"tag": tag, "a_pct": a_pct, "b_pct": b_pct, "gap": round(abs(a_pct - b_pct), 1)})
    shared = [s for s in shares if s["a_pct"] > 0 and s["b_pct"] > 0]

    shared_artists = _rows(
        cur,
        f"""
        WITH {played}
        SELECT (array_agg(artist_name ORDER BY a_plays + b_plays DESC, artist_name))[1] AS artist_name,
               SUM(a_plays) AS a_plays, SUM(b_plays) AS b_plays
        FROM played GROUP BY lower(artist_name)
        HAVING SUM(a_plays) > 0 AND SUM(b_plays) > 0
        ORDER BY SUM(a_plays + b_plays) DESC, lower(artist_name)
        """,
        a_id, other_id=b_id,
    )
    return {
        "score": round(100 * recommender.cosine(a_plays, b_plays), 1),
        "shared_artist_count": len(shared_artists),
        "shared_artists": shared_artists[:25],
        "shared_tags": sorted(shared, key=lambda s: -(s["a_pct"] + s["b_pct"]))[:15],
        "divergent_tags": sorted(shares, key=lambda s: -s["gap"])[:10],
    }
