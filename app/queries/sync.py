def get_user(cur, username: str):
    """(user_id, last_synced_at) for an existing user, or None if new."""
    cur.execute(
        "SELECT id, last_synced_at FROM users WHERE lastfm_username = %s",
        (username.strip().lower(),),
    )
    return cur.fetchone()


def create_user(cur, username: str) -> int:
    username = username.strip().lower()
    cur.execute(
        """INSERT INTO users (lastfm_username) VALUES (%s)
           ON CONFLICT (lastfm_username) DO UPDATE
           SET lastfm_username = EXCLUDED.lastfm_username
           RETURNING id""",
        (username,),
    )
    return cur.fetchone()[0]


def insert_scrobble(cur, user_id: int, track: dict) -> None:
    # leans on UNIQUE(user_id, track_name, listened_at) in schema.sql, so a
    # duplicate scrobble is skipped rather than raised. NOT EXISTS covers what that
    # key cannot: Last.fm corrects a title's casing after the fact, so re-reading
    # the play would store it a second time.
    cur.execute(
        """
        INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
        SELECT %(user_id)s, %(artist)s, %(name)s, %(album)s, to_timestamp(%(uts)s)
        WHERE NOT EXISTS (
            SELECT 1 FROM scrobbles
            WHERE user_id = %(user_id)s
              AND listened_at = to_timestamp(%(uts)s)
              AND lower(track_name) = lower(%(name)s)
        )
        ON CONFLICT (user_id, track_name, listened_at) DO NOTHING
        """,
        {
            "user_id": user_id,
            "artist": track["artist"],
            "name": track["name"],
            "album": track["album"],
            "uts": int(track["uts"]),
        },
    )


def update_last_synced(cur, user_id: int, synced_at) -> None:
    # stamped with the sync's start, not now(). pages come newest first, so a
    # play scrobbled mid-sync sits on a page already read. a start-time mark
    # re-fetches that overlap and ON CONFLICT dedups it. an end-time mark would
    # skip those plays forever.
    cur.execute(
        "UPDATE users SET last_synced_at = %s WHERE id = %s", (synced_at, user_id)
    )


def get_tracks_missing_durations(cur, user_id: int | None = None):
    """work list for the duration backfill: (artist, track) pairs in scrobbles
    but not in track_durations. NOT EXISTS is what makes it incremental. pass
    user_id for one user, omit it for the global sweep."""
    if user_id is None:
        cur.execute(
            """
            SELECT DISTINCT s.artist_name, s.track_name
            FROM scrobbles s
            WHERE NOT EXISTS (
                SELECT 1 FROM track_durations d
                WHERE d.artist_name = s.artist_name
                  AND d.track_name  = s.track_name
            )
            """
        )
    else:
        cur.execute(
            """
            SELECT DISTINCT s.artist_name, s.track_name
            FROM scrobbles s
            WHERE s.user_id = %s
              AND NOT EXISTS (
                SELECT 1 FROM track_durations d
                WHERE d.artist_name = s.artist_name
                  AND d.track_name  = s.track_name
            )
            """,
            (user_id,),
        )
    return cur.fetchall()


def insert_track_duration(cur, artist_name: str, track_name: str, duration_ms: int) -> None:
    # two overlapping passes cannot double-insert, and a re-run is harmless.
    # durations do not change.
    cur.execute(
        """
        INSERT INTO track_durations (artist_name, track_name, duration_ms)
        VALUES (%s, %s, %s)
        ON CONFLICT (artist_name, track_name) DO NOTHING
        """,
        (artist_name, track_name, duration_ms),
    )


def get_artists_missing_tags(cur, user_id: int | None = None):
    """work list for the tag backfill: artists in scrobbles with no rows in
    artist_tags. same shape and user_id semantics as durations above."""
    if user_id is None:
        cur.execute(
            """
            SELECT DISTINCT s.artist_name
            FROM scrobbles s
            WHERE NOT EXISTS (
                SELECT 1 FROM artist_tags a WHERE a.artist_name = s.artist_name
            )
            """
        )
    else:
        cur.execute(
            """
            SELECT DISTINCT s.artist_name
            FROM scrobbles s
            WHERE s.user_id = %s
              AND NOT EXISTS (
                SELECT 1 FROM artist_tags a WHERE a.artist_name = s.artist_name
            )
            """,
            (user_id,),
        )
    return cur.fetchall()


def insert_artist_tag(cur, artist_name: str, tag: str, weight: int) -> None:
    # overlapping or re-run passes stay idempotent
    cur.execute(
        """
        INSERT INTO artist_tags (artist_name, tag, weight)
        VALUES (%s, %s, %s)
        ON CONFLICT (artist_name, tag) DO NOTHING
        """,
        (artist_name, tag, weight),
    )
