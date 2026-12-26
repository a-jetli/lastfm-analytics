"""habits: patterns pulled from a listener's whole history, each shown only when
it is really there. at most HABIT_LIMIT examples each, biggest first.

the thresholds were tuned against six real histories. looser rules filled every
page with coincidences, and tighter ones left a six-month history with nothing."""

from app.queries.analytics import ARTISTS_CTE, DAILY_CTE, fold

HABIT_LIMIT = 5

# comebacks: a few plays, a real gap, then a return that lasted
GAP_DAYS = 60
COMEBACK_BEFORE_PLAYS, COMEBACK_BEFORE_DAYS = 5, 2
COMEBACK_AFTER_PLAYS, COMEBACK_AFTER_DAYS = 3, 2

# growers: barely touched for months, then 20 plays inside 30 days
GROWER_WAIT_DAYS, GROWER_BEFORE_PLAYS, GROWER_CLICK_PLAYS = 180, 10, 20

# instant favorites. the first month of a history is skipped, because everything
# looks new in it
INSTANT_SKIP_DAYS, INSTANT_PLAYS, INSTANT_DAYS = 30, 20, 3

# one-song artists
ONE_SONG_PLAYS, ONE_SONG_SHARE, ONE_SONG_DAYS = 15, 0.85, 5

# sessions end at a break longer than this
SESSION_BREAK_MINUTES, SESSION_MIN_HOURS = 20, 5

# each one reads `artists` and `daily`, which get_habits builds once for all five
HABITS = {
    "comebacks": f"""
        WITH around AS (
            SELECT akey, day AS return_day,
                   day - LAG(day) OVER so_far - 1 AS gap_days,
                   MIN(day)     OVER so_far AS first_day,
                   LAG(day)     OVER so_far AS last_day,
                   SUM(d.plays) OVER before AS plays_before,
                   COUNT(*)     OVER before AS days_before,
                   SUM(d.plays) OVER after  AS plays_after,
                   COUNT(*)     OVER after  AS days_after
            FROM daily d JOIN artists a USING (akey)
            WHERE a.plays >= {COMEBACK_BEFORE_PLAYS + COMEBACK_AFTER_PLAYS}
            WINDOW so_far AS (PARTITION BY akey ORDER BY day),
                   before AS (so_far ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING),
                   after  AS (so_far RANGE BETWEEN CURRENT ROW AND INTERVAL '29 days' FOLLOWING)
        ),
        best AS (
            SELECT DISTINCT ON (akey) *,
                   sqrt(plays_before * plays_after) * ln(gap_days / 30.0) AS size
            FROM around
            WHERE gap_days >= {GAP_DAYS}
              AND plays_before >= {COMEBACK_BEFORE_PLAYS} AND days_before >= {COMEBACK_BEFORE_DAYS}
              AND plays_after >= {COMEBACK_AFTER_PLAYS} AND days_after >= {COMEBACK_AFTER_DAYS}
            ORDER BY akey, size DESC, return_day DESC
        )
        SELECT artist_name, first_day, last_day, return_day, gap_days, plays_before, plays_after
        FROM best JOIN artists USING (akey)
        ORDER BY size DESC, artist_name""",
    "growers": f"""
        WITH rolling AS (
            SELECT akey, day,
                   MIN(day)     OVER so_far AS first_day,
                   SUM(d.plays) OVER so_far AS plays_so_far,
                   SUM(d.plays) OVER month  AS month_plays,
                   MIN(day)     OVER month  AS click_day
            FROM daily d JOIN artists a USING (akey)
            WHERE a.plays >= {GROWER_CLICK_PLAYS}
            WINDOW so_far AS (PARTITION BY akey ORDER BY day),
                   month  AS (so_far RANGE BETWEEN INTERVAL '29 days' PRECEDING AND CURRENT ROW)
        ),
        clicked AS (  -- the first time a month added up
            SELECT DISTINCT ON (akey) *, click_day - first_day AS wait_days
            FROM rolling WHERE month_plays >= {GROWER_CLICK_PLAYS}
            ORDER BY akey, day
        )
        SELECT artist_name, first_day, click_day, wait_days, plays AS total_plays
        FROM clicked JOIN artists USING (akey)
        WHERE wait_days >= {GROWER_WAIT_DAYS}
          AND plays_so_far - month_plays BETWEEN 1 AND {GROWER_BEFORE_PLAYS}
        ORDER BY total_plays DESC, artist_name""",
    "instant_favorites": f"""
        WITH firsts AS (SELECT akey, MIN(day) AS first_day FROM daily GROUP BY akey)
        SELECT a.artist_name, f.first_day, SUM(d.plays) AS week_plays, a.plays AS total_plays
        FROM firsts f
        JOIN daily d ON d.akey = f.akey AND d.day < f.first_day + 7
        JOIN artists a ON a.akey = f.akey
        WHERE f.first_day >= (SELECT MIN(day) FROM daily) + {INSTANT_SKIP_DAYS}
        GROUP BY a.artist_name, f.first_day, a.plays
        HAVING SUM(d.plays) >= {INSTANT_PLAYS} AND COUNT(*) >= {INSTANT_DAYS}
        ORDER BY week_plays DESC, a.artist_name""",
    "one_song_artists": f"""
        SELECT a.artist_name, t.track_name, t.track_plays, a.plays AS total_plays
        FROM (
            SELECT akey, SUM(n) AS track_plays,
                   (array_agg(track_name ORDER BY n DESC, track_name))[1] AS track_name
            FROM (
                SELECT {fold("artist_name")} AS akey, track_name, COUNT(*)::int AS n
                FROM scrobbles WHERE user_id = %(user_id)s GROUP BY 1, 2
            ) spelled
            GROUP BY akey, {fold("track_name")}
            HAVING SUM(n) >= {ONE_SONG_PLAYS}
        ) t
        JOIN artists a USING (akey)
        JOIN (SELECT akey, COUNT(*) AS days FROM daily GROUP BY akey) active USING (akey)
        WHERE t.track_plays >= {ONE_SONG_SHARE} * a.plays AND active.days >= {ONE_SONG_DAYS}
        ORDER BY t.track_plays DESC, a.artist_name""",
    "long_sessions": f"""
        WITH gaps AS (
            SELECT listened_at,
                   listened_at - LAG(listened_at) OVER (ORDER BY listened_at)
                       > INTERVAL '{SESSION_BREAK_MINUTES} minutes' AS breaks
            FROM scrobbles WHERE user_id = %(user_id)s
        ),
        numbered AS (
            SELECT listened_at, COUNT(*) FILTER (WHERE breaks) OVER (ORDER BY listened_at) AS session
            FROM gaps
        ),
        sessions AS (
            SELECT MIN(listened_at) AS started, COUNT(*) AS plays,
                   MAX(listened_at) - MIN(listened_at) AS length
            FROM numbered GROUP BY session
        )
        SELECT started AT TIME ZONE %(tz)s AS started, plays,
               ROUND(EXTRACT(EPOCH FROM length) / 3600.0, 1) AS hours
        FROM sessions WHERE length >= INTERVAL '{SESSION_MIN_HOURS} hours'
        ORDER BY length DESC""",
}


def get_habits(cur, user_id: int, tz: str = "UTC") -> dict:
    """{habit: rows}, leaving out any habit this history does not show. the rows
    come back as json, so days are iso strings."""
    lists = ", ".join(
        f"(SELECT json_agg(h) FROM ({sql} LIMIT {HABIT_LIMIT}) h) AS {name}"
        for name, sql in HABITS.items()
    )
    cur.execute(f"WITH {ARTISTS_CTE}, {DAILY_CTE} SELECT {lists}",
                {"user_id": user_id, "tz": tz, "days": None})
    return {name: rows for name, rows in cur.fetchone().items() if rows}
