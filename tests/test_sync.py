"""incremental sync against a fake Last.fm that behaves like the real one: a play
is stamped with when it started, but only appears once it has been submitted.
"""

from datetime import datetime, timedelta, timezone

import pytest

NOW = datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture
def lastfm_plays(db_url, conn, monkeypatch):
    """the plays the fake Last.fm currently lists, as {track: started_at}."""
    from app import db, lastfm, sync_service

    plays = {}

    def getrecents(username, page=1, limit=1000, since=None):
        return [
            {"artist": "Artist", "name": name, "album": None, "uts": int(started.timestamp())}
            for name, started in plays.items()
            if since is None or started.timestamp() >= since
        ], 1

    monkeypatch.setattr(db, "DATABASE_URL", db_url)
    monkeypatch.setattr(lastfm, "getrecents", getrecents)
    monkeypatch.setattr(lastfm, "get_loved_tracks", lambda *a, **k: [])
    monkeypatch.setattr(sync_service, "_backfill_durations", lambda *a: None)
    monkeypatch.setattr(sync_service, "_backfill_artist_tags", lambda *a: None)
    return plays


def _stored(conn):
    conn.rollback()  # see what the sync's own connection committed
    return sorted(r[0] for r in conn.execute("SELECT track_name FROM scrobbles"))


def _load(conn):
    from app import sync_service

    user_id, _ = sync_service.join("bob", force=True, wait=True)
    return user_id


def _hourly_pass(conn):
    from app import sync_service

    conn.execute("UPDATE users SET last_synced_at = last_synced_at - interval '25 hours'")
    conn.commit()
    sync_service._sync_all_stale()


@pytest.mark.parametrize("sync_again", [_load, _hourly_pass])
def test_plays_submitted_after_a_sync_but_started_before_it_are_kept(
    lastfm_plays, conn, sync_again
):
    lastfm_plays["Finished"] = NOW - timedelta(hours=1)
    _load(conn)
    assert _stored(conn) == ["Finished"]

    # playing while that sync ran, and an offline phone uploading a week later
    lastfm_plays["Was playing"] = NOW - timedelta(minutes=3)
    lastfm_plays["Offline"] = NOW - timedelta(days=12)
    sync_again(conn)

    assert _stored(conn) == ["Finished", "Offline", "Was playing"]


def test_repeat_syncs_do_not_refetch_the_whole_history(lastfm_plays, conn):
    _load(conn)
    lastfm_plays["Ancient"] = NOW - timedelta(days=60)
    _load(conn)
    assert _stored(conn) == []


def test_a_play_whose_casing_last_fm_corrects_later_is_not_counted_twice(lastfm_plays, conn):
    started = NOW - timedelta(hours=1)
    lastfm_plays["Firestarter"] = started
    _load(conn)
    del lastfm_plays["Firestarter"]
    lastfm_plays["FIRESTARTER"] = started
    # bulk uploads really do stamp different songs with the same second
    lastfm_plays["Breathe"] = started
    _load(conn)

    assert _stored(conn) == ["Breathe", "Firestarter"]


def test_the_demo_listener_syncs_without_asking_lastfm(db_url, conn, monkeypatch):
    """lengths and genres included, and loading again adds no play twice."""
    from app import db, lastfm, sync_service
    from app.queries import sync as qsync

    asked = []
    monkeypatch.setattr(lastfm.requests, "get", lambda *a, **k: asked.append(k))
    monkeypatch.setattr(db, "DATABASE_URL", db_url)
    monkeypatch.setattr(sync_service, "PAGE_PAUSE_SECONDS", 0)
    monkeypatch.setattr(sync_service, "WAIT_BUDGET_SECONDS", 30)
    with conn.cursor() as cur:  # a recent mark, so this reads weeks and not two years
        qsync.update_last_synced(cur, qsync.create_user(cur, "demo"), NOW - timedelta(days=20))
    conn.commit()

    sync_service.join(" Demo ", force=True, wait=True)
    first = _stored(conn)
    sync_service.join("demo", force=True, wait=True)

    assert len(first) > 300
    assert len(_stored(conn)) - len(first) <= 1  # a song may start between the two loads
    missing = conn.execute(
        """SELECT count(*) FROM scrobbles s WHERE NOT EXISTS (
               SELECT 1 FROM track_durations d
               WHERE (d.artist_name, d.track_name) = (s.artist_name, s.track_name))
           OR NOT EXISTS (SELECT 1 FROM artist_tags t WHERE t.artist_name = s.artist_name)"""
    ).fetchone()[0]
    loved = conn.execute("SELECT count(*) FROM loved_tracks").fetchone()[0]
    assert (missing, loved, asked) == (0, 25, [])
