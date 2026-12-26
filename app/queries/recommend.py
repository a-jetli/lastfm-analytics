"""sql for the recommender: load the raw material (tag corpus, a user's plays)
and cache the results. the vector math is in app/recommender.py. this file only
moves rows in and out of postgres, mirroring queries/sync.py.

artists and tracks are matched on lower() throughout. split by casing, an artist
could win two slots, slip past the already-played check, or show up twice.
"""

from app.queries.analytics import artists_sql

# recent window in days for both taste evidence and candidate seeding, anchored
# to each user's latest play so inactive accounts still have a recent phase.
RECENT_WINDOW_DAYS = 30
# how many top artists to ask for similars, and how many each. 10 x 10 is at
# most 100 names per user per pass, and after the first run nearly all are known.
SEED_ARTISTS = 10
SIMILAR_PER_ARTIST = 10
# an artist counts as a favorite if it is in the user's top N by plays
FAVORITE_ARTISTS = 15
# per-artist caps on the two song lists, both there to stop one artist filling
# the panel. the favourites list round-robins on the first, the gateway list
# shows at most the second under each recommended artist.
TRACKS_PER_FAVORITE = 2
GATEWAY_TRACKS = 3
# what makes other listeners' plays a peer pick: at least this many of them, each
# on at least this many days. days are capped so one obsessive fan cannot outvote
# balanced repeat listening.
PEER_TRACK_MIN_LISTENERS = 2
PEER_TRACK_MIN_DAYS = 2
PEER_TRACK_DAYS_CAP = 5


def _recent(user: str) -> str:
    return f"""listened_at >= (SELECT MAX(listened_at) FROM scrobbles WHERE user_id = {user})
                              - make_interval(days => {RECENT_WINDOW_DAYS})"""


def _not_blocked(alias: str) -> str:
    return f"""NOT EXISTS (
        SELECT 1 FROM artist_feedback f
        WHERE f.user_id = {alias}.user_id AND f.verdict = 'block'
          AND lower(f.artist_name) = lower({alias}.artist_name))"""


def _top_artists_sql(where: str, limit: int) -> str:
    """one user's most played unblocked artists, ties in dictionary order.
    `where` names the user."""
    return f"""
        SELECT akey, artist_name, plays FROM ({artists_sql(where)}) a
        WHERE {_not_blocked("a")}
        ORDER BY plays DESC, akey COLLATE "default" LIMIT {limit}"""


def _active_recommendations_sql(where: str = "TRUE") -> str:
    """cached recommendations minus artists played or blocked since the rebuild."""
    return f"""
        SELECT DISTINCT ON (r.user_id, lower(r.artist_name))
               r.artist_name, lower(r.artist_name) AS akey, r.score, r.rank
        FROM recommendations r
        WHERE {where} AND {_not_blocked("r")} AND NOT EXISTS (
            SELECT 1 FROM scrobbles s
            WHERE s.user_id = r.user_id AND lower(s.artist_name) = lower(r.artist_name))
        ORDER BY r.user_id, lower(r.artist_name), r.rank, r.score DESC, r.artist_name"""


def _top_tracks_sql(artists: str) -> str:
    """the cached top tracks of every artist in the cte `artists`, one per title."""
    return f"""
        SELECT DISTINCT ON (a.akey, lower(t.track_name))
               a.akey, lower(t.track_name) AS tkey, t.track_name, t.rank AS track_rank
        FROM {artists} a JOIN artist_top_tracks t ON lower(t.artist_name) = a.akey
        WHERE t.track_name <> ''
        ORDER BY a.akey, lower(t.track_name), t.rank,
                 (t.artist_name = a.artist_name) DESC, t.track_name"""


def get_tag_corpus(cur):
    """flat (artist, tag, weight) rows for the artist vectors."""
    cur.execute(
        """
        WITH tags AS MATERIALIZED (
            SELECT lower(artist_name) AS akey, * FROM artist_tags_clean
        ),
        shown AS (
            SELECT akey, (array_agg(artist_name ORDER BY n DESC, artist_name))[1] AS display
            FROM (SELECT akey, artist_name, COUNT(*) AS n FROM tags GROUP BY 1, 2) spelled
            GROUP BY akey
        )
        SELECT display AS artist_name, tag, MAX(weight) AS weight
        FROM tags JOIN shown USING (akey)
        GROUP BY display, tag
        """
    )
    return cur.fetchall()


def get_user_play_counts(cur, user_id: int):
    """(artist_name, all_time_plays, recent_plays) for every artist played, since
    the caller also uses it as the list of artists not to recommend."""
    cur.execute(
        f"""
        SELECT (array_agg(artist_name ORDER BY n DESC, artist_name))[1] AS artist_name,
               SUM(n)::double precision      AS all_time_plays,
               SUM(recent)::double precision AS recent_plays
        FROM (
            SELECT artist_name, COUNT(*) AS n,
                   COUNT(*) FILTER (WHERE {_recent("%(user_id)s")}) AS recent
            FROM scrobbles WHERE user_id = %(user_id)s GROUP BY artist_name
        ) spelled
        GROUP BY lower(artist_name)
        """,
        {"user_id": user_id},
    )
    return cur.fetchall()


def get_user_loved_artists(cur, user_id: int):
    """(artist_name, loved_track_count) per artist the user has loved."""
    cur.execute(
        """
        SELECT mode() WITHIN GROUP (ORDER BY artist_name) AS artist_name,
               COUNT(DISTINCT lower(track_name)) AS loved_count
        FROM loved_tracks WHERE user_id = %s
        GROUP BY lower(artist_name)
        """,
        (user_id,),
    )
    return cur.fetchall()


def get_artist_similars(cur, artist_names: list[str]) -> dict[str, list[str]]:
    """cached similar artist lists keyed by lowercase artist_name."""
    cur.execute(
        "SELECT artist_name, names FROM artist_similars WHERE artist_name = ANY(%s)",
        ([name.lower() for name in artist_names],),
    )
    return dict(cur.fetchall())


def get_all_user_ids(cur):
    cur.execute("SELECT id FROM users")
    return [row[0] for row in cur.fetchall()]


def replace_recommendations(cur, user_id: int, ranked: list[tuple[str, float]]) -> None:
    """swap a user's cached recommendations for a fresh list. the caller commits
    once after, so a reader never sees a half-written set."""
    cur.execute("DELETE FROM recommendations WHERE user_id = %s", (user_id,))
    cur.executemany(
        """
        INSERT INTO recommendations (user_id, artist_name, score, rank)
        VALUES (%s, %s, %s, %s)
        """,
        [
            (user_id, artist_name, score, rank)
            for rank, (artist_name, score) in enumerate(ranked, start=1)
        ],
    )


def set_feedback(cur, user_id: int, artist_name: str, verdict: str) -> None:
    """record "more like this" (seed) or "not interested" (block).

    upsert on the case-insensitive key, so flipping a verdict replaces it rather
    than leaving both."""
    cur.execute(
        """
        INSERT INTO artist_feedback (user_id, artist_name, verdict)
        VALUES (%s, %s, %s)
        ON CONFLICT (user_id, lower(artist_name)) DO UPDATE
            SET artist_name = EXCLUDED.artist_name, verdict = EXCLUDED.verdict
        """,
        (user_id, artist_name, verdict),
    )


def clear_feedback(cur, user_id: int, artist_name: str) -> None:
    cur.execute(
        "DELETE FROM artist_feedback WHERE user_id = %s AND lower(artist_name) = lower(%s)",
        (user_id, artist_name),
    )


def get_feedback(cur, user_id: int):
    """(artist_name, verdict) for every artist this user has an opinion on."""
    cur.execute(
        """
        SELECT artist_name, verdict FROM artist_feedback
        WHERE user_id = %s ORDER BY verdict, lower(artist_name)
        """,
        (user_id,),
    )
    return cur.fetchall()


def drop_recommendation(cur, user_id: int, artist_name: str) -> None:
    cur.execute(
        "DELETE FROM recommendations WHERE user_id = %s AND lower(artist_name) = lower(%s)",
        (user_id, artist_name),
    )


# artists worth asking about: every user's seeds and recent favorites
_WANTED_CTE = f"""wanted AS (
        SELECT t.artist_name FROM users u CROSS JOIN LATERAL (
            {_top_artists_sql(f"s.user_id = u.id AND {_recent('u.id')}", SEED_ARTISTS)}
        ) t
        UNION ALL
        SELECT artist_name FROM artist_feedback WHERE verdict = 'seed'
    )"""


def get_artists_missing_similars(cur) -> list[str]:
    cur.execute(
        f"""
        WITH {_WANTED_CTE}
        SELECT mode() WITHIN GROUP (ORDER BY artist_name) FROM wanted
        WHERE lower(artist_name) NOT IN (SELECT artist_name FROM artist_similars)
        GROUP BY lower(artist_name)
        ORDER BY lower(artist_name)
        """
    )
    return [row[0] for row in cur.fetchall()]


def insert_artist_similars(cur, artist_name: str, names: list[str]) -> None:
    """cache one artist's similar list under its lowercase key, best first,
    keeping the first spelling of each name."""
    first_spelling: dict[str, str] = {}
    for name in filter(None, names):
        first_spelling.setdefault(name.lower(), name)
    cur.execute(
        """
        INSERT INTO artist_similars (artist_name, names)
        VALUES (%s, %s::text[])
        ON CONFLICT (artist_name) DO NOTHING
        """,
        (artist_name.lower(), list(first_spelling.values())[:SIMILAR_PER_ARTIST]),
    )


def get_cached_similar_candidates(cur) -> list[str]:
    """every distinct name similar to a wanted artist."""
    cur.execute(
        f"""
        WITH {_WANTED_CTE}
        SELECT DISTINCT ON (lower(c.name)) c.name
        FROM artist_similars a
        CROSS JOIN LATERAL unnest(a.names) WITH ORDINALITY AS c(name, ord)
        WHERE c.name <> '' AND a.artist_name IN (SELECT lower(artist_name) FROM wanted)
        ORDER BY lower(c.name), a.artist_name, c.ord
        """
    )
    return [row[0] for row in cur.fetchall()]


def filter_unknown_artists(cur, names: list[str]) -> list[str]:
    """of `names`, the ones with no tags yet and no plays by anyone.

    this is what bounds the api cost. a user's first pass fetches up to ~100
    artists and later passes fetch almost none, as the corpus converges."""
    cur.execute(
        """
        SELECT n FROM unnest(%s::text[]) AS n
        WHERE NOT EXISTS (SELECT 1 FROM artist_tags a WHERE lower(a.artist_name) = lower(n))
          AND NOT EXISTS (SELECT 1 FROM scrobbles s WHERE lower(s.artist_name) = lower(n))
        """,
        (names,),
    )
    return [row[0] for row in cur.fetchall()]


def get_artists_missing_top_tracks(cur):
    """every user's favorites plus every active recommended artist, minus the
    ones already cached."""
    cur.execute(
        f"""
        WITH wanted AS (
            SELECT artist_name FROM ({_active_recommendations_sql()}) recommended
            UNION ALL
            SELECT t.artist_name FROM users u CROSS JOIN LATERAL (
                {_top_artists_sql("s.user_id = u.id", FAVORITE_ARTISTS)}
            ) t
        )
        SELECT mode() WITHIN GROUP (ORDER BY artist_name) AS artist_name FROM wanted
        WHERE lower(artist_name) NOT IN (SELECT lower(artist_name) FROM artist_top_tracks)
        GROUP BY lower(artist_name)
        ORDER BY lower(artist_name)
        """
    )
    return cur.fetchall()


def insert_top_track(cur, artist_name: str, track_name: str, rank: int) -> None:
    # overlapping or re-run passes stay idempotent
    cur.execute(
        """
        INSERT INTO artist_top_tracks (artist_name, track_name, rank)
        VALUES (%s, %s, %s)
        ON CONFLICT (artist_name, track_name) DO NOTHING
        """,
        (artist_name, track_name, rank),
    )


def get_recommendations(cur, user_id: int):
    cur.execute(
        f"""
        SELECT artist_name, score, rank
        FROM ({_active_recommendations_sql("r.user_id = %(user_id)s")}) recommended
        ORDER BY rank, artist_name
        """,
        {"user_id": user_id},
    )
    return cur.fetchall()


def get_song_recs_favorites(cur, user_id: int):
    """tracks by the user's favorite artists that they have never played.

    per artist, the slots go to the most popular global track, then one peer
    pick (something other listeners here keep playing that is not in the global
    list), then the next global tracks.

    capped at TRACKS_PER_FAVORITE per artist and ordered round-robin, so 25
    slots cover ~13 artists. ordered by plays DESC it read as "here are two
    bands", which is not a discovery list."""
    cur.execute(
        f"""
        WITH favorites AS MATERIALIZED (
            {_top_artists_sql("s.user_id = %(user_id)s", FAVORITE_ARTISTS)}
        ),
        plays AS MATERIALIZED (  -- everyone's plays of those artists
            SELECT f.akey, lower(s.track_name) AS tkey, s.track_name, s.user_id, s.listened_at
            FROM scrobbles s JOIN favorites f ON lower(s.artist_name) = f.akey
            WHERE s.track_name <> ''
        ),
        played AS (SELECT akey, tkey FROM plays WHERE user_id = %(user_id)s),
        global_tracks AS ({_top_tracks_sql("favorites")}),
        fans AS (  -- one row per track and listener who keeps coming back to it
            SELECT akey, tkey, mode() WITHIN GROUP (ORDER BY track_name) AS track_name,
                   COUNT(DISTINCT (listened_at AT TIME ZONE 'UTC')::date) AS play_days
            FROM plays JOIN users u ON u.id = user_id
            WHERE user_id <> %(user_id)s AND last_synced_at IS NOT NULL
              AND NOT starts_with(lastfm_username, 'seed:')
              AND (akey, tkey) NOT IN (SELECT akey, tkey FROM played)
              AND (akey, tkey) NOT IN (SELECT akey, tkey FROM global_tracks)
            GROUP BY akey, tkey, user_id
            HAVING COUNT(DISTINCT (listened_at AT TIME ZONE 'UTC')::date) >= {PEER_TRACK_MIN_DAYS}
        ),
        peer_picks AS (
            SELECT DISTINCT ON (akey) akey, mode() WITHIN GROUP (ORDER BY track_name) AS track_name
            FROM fans GROUP BY akey, tkey
            HAVING COUNT(*) >= {PEER_TRACK_MIN_LISTENERS}
            ORDER BY akey, COUNT(*) DESC, SUM(LEAST(play_days, {PEER_TRACK_DAYS_CAP})) DESC, tkey
        ),
        slots AS (  -- global tracks take slots 1, 3, 4 and so on, the peer pick takes 2
            SELECT akey, track_name, n + (n > 1)::int AS slot
            FROM (
                SELECT akey, track_name,
                       ROW_NUMBER() OVER (PARTITION BY akey ORDER BY track_rank, track_name) AS n
                FROM global_tracks WHERE (akey, tkey) NOT IN (SELECT akey, tkey FROM played)
            ) unplayed
            UNION ALL
            SELECT akey, track_name, 2 FROM peer_picks
        ),
        picks AS (
            SELECT *, ROW_NUMBER() OVER (PARTITION BY akey ORDER BY slot) AS per_artist FROM slots
        )
        SELECT artist_name, track_name, plays AS your_artist_plays
        FROM picks JOIN favorites USING (akey)
        WHERE per_artist <= {TRACKS_PER_FAVORITE}
        ORDER BY per_artist, plays DESC, akey COLLATE "default"
        LIMIT 25
        """,
        {"user_id": user_id},
    )
    return cur.fetchall()


def get_song_recs_discovery(cur, user_id: int):
    """entry points into the recommended artists: the top few tracks of each, best
    match first. the page groups these under their artist, so they carry the same
    spelling as get_recommendations."""
    cur.execute(
        f"""
        WITH recommended AS ({_active_recommendations_sql("r.user_id = %(user_id)s")}),
        tracks AS (
            SELECT *, ROW_NUMBER() OVER (PARTITION BY akey ORDER BY track_rank, track_name) AS n
            FROM ({_top_tracks_sql("recommended")}) t
        )
        SELECT artist_name, track_name, score AS artist_score
        FROM tracks JOIN recommended USING (akey)
        WHERE n <= {GATEWAY_TRACKS}
        ORDER BY rank, artist_name, n
        """,
        {"user_id": user_id},
    )
    return cur.fetchall()
