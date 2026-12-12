"""Last.fm usernames are case-insensitive, so every casing must reach one account:
through the routes, at the database, and in the migration that merges accounts
created before the app lowercased its input.
"""

from datetime import timedelta
from pathlib import Path

import psycopg
import pytest

from app.queries import sync as qsync
from tests.conftest import at
from tests.test_api import client  # noqa: F401

MIGRATION = (
    Path(__file__).resolve().parent.parent / "migrations" / "001_lowercase_usernames.sql"
)
CASINGS = ["moonlitwaffle", "MoonlitWaffle", "MOONLITWAFFLE", "mOONLITwAFFLE", " MoonlitWaffle "]


def _usernames(conn):
    return [r[0] for r in conn.execute("SELECT lastfm_username FROM users ORDER BY 1")]


def test_every_casing_of_a_new_name_joins_one_account(client, conn, monkeypatch):  # noqa: F811
    from app import lastfm

    monkeypatch.setattr(lastfm, "getrecents", lambda *a, **k: ([], 1))
    replies = [client.post(f"/sync/{name}") for name in CASINGS]

    assert [r.status_code for r in replies] == [200] * len(CASINGS)
    assert [r.json()["status"] for r in replies] == ["syncing"] + ["refreshing"] * 4
    assert _usernames(conn) == ["alice", "moonlitwaffle"]


def test_every_casing_of_a_made_up_name_fails_the_same_way(client, conn, monkeypatch):  # noqa: F811
    from app import lastfm

    asked = []

    def not_found(username, *args, **kwargs):
        asked.append(username)
        raise lastfm.LastfmUserNotFound(username)

    monkeypatch.setattr(lastfm, "getrecents", not_found)
    for name in CASINGS:
        assert client.post(f"/sync/{name}").status_code == 404
        assert client.get(f"/sync/{name}/status").status_code == 404
        assert client.get(f"/analytics/{name}/streaks").status_code == 404
        assert client.get(f"/analytics/alice/compatibility/{name}").status_code == 404

    assert set(asked) == {"moonlitwaffle"}
    assert _usernames(conn) == ["alice"]


def test_database_rejects_a_username_with_capitals(conn):
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO users (lastfm_username) VALUES ('MoonlitWaffle')")


def _play(conn, user_id, track, when):
    with conn.cursor() as cur:
        qsync.insert_scrobble(
            cur,
            user_id,
            {"artist": "Artist", "name": track, "album": None, "uts": int(when.timestamp())},
        )


def test_migration_merges_case_variants_without_losing_plays(conn, alice):
    conn.execute("ALTER TABLE users DROP CONSTRAINT users_lastfm_username_lowercase")
    ids = {}
    for name, synced in [
        ("MoonlitWaffle", at(3, 0)),
        ("moonlitwaffle", at(5, 0)),
        ("MOONLITWAFFLE", None),
        ("SoloCapital", at(4, 0)),
    ]:
        ids[name] = conn.execute(
            "INSERT INTO users (lastfm_username, last_synced_at) VALUES (%s, %s) RETURNING id",
            (name, synced),
        ).fetchone()[0]

    shared, only_old, only_kept, only_third = at(1, 1), at(1, 2), at(1, 3), at(1, 4)
    _play(conn, ids["MoonlitWaffle"], "Shared", shared)
    _play(conn, ids["moonlitwaffle"], "Shared", shared)
    _play(conn, ids["MOONLITWAFFLE"], "Shared", shared)
    _play(conn, ids["MoonlitWaffle"], "Only old", only_old)
    _play(conn, ids["moonlitwaffle"], "Only kept", only_kept)
    _play(conn, ids["MOONLITWAFFLE"], "Only third", only_third)
    _play(conn, ids["SoloCapital"], "Solo", shared)
    # the same song at another time is a separate play, not a duplicate
    _play(conn, ids["MoonlitWaffle"], "Shared", shared + timedelta(hours=9))
    for name, artist, verdict in [
        ("moonlitwaffle", "Cher", "seed"),
        ("MoonlitWaffle", "CHER", "block"),
        ("MoonlitWaffle", "Queen", "block"),
    ]:
        conn.execute(
            "INSERT INTO artist_feedback (user_id, artist_name, verdict) VALUES (%s, %s, %s)",
            (ids[name], artist, verdict),
        )
    conn.execute(
        "INSERT INTO recommendations (user_id, artist_name, score, rank) VALUES (%s, 'X', 0.5, 1)",
        (ids["MoonlitWaffle"],),
    )
    conn.commit()

    for _ in range(2):  # a re-run must change nothing
        conn.execute(MIGRATION.read_text())

        assert _usernames(conn) == ["alice", "moonlitwaffle", "solocapital"]
        kept, synced = conn.execute(
            "SELECT id, last_synced_at FROM users WHERE lastfm_username = 'moonlitwaffle'"
        ).fetchone()
        assert kept == ids["moonlitwaffle"]
        assert synced == at(3, 0)
        plays = conn.execute(
            "SELECT track_name, listened_at FROM scrobbles WHERE user_id = %s", (kept,)
        ).fetchall()
        assert sorted(plays) == sorted([
            ("Shared", shared),
            ("Shared", shared + timedelta(hours=9)),
            ("Only old", only_old),
            ("Only kept", only_kept),
            ("Only third", only_third),
        ])
        feedback = conn.execute(
            "SELECT artist_name, verdict FROM artist_feedback WHERE user_id = %s ORDER BY 1",
            (kept,),
        ).fetchall()
        assert feedback == [("Cher", "seed"), ("Queen", "block")]
        assert conn.execute(
            "SELECT COUNT(*) FROM scrobbles WHERE user_id IN (%s, %s)",
            (ids["SoloCapital"], alice),
        ).fetchone()[0] == 13
        conn.commit()

    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO users (lastfm_username) VALUES ('MoonlitWaffle')")
