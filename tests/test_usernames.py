"""Last.fm usernames are case-insensitive, so every casing must reach one account:
through the routes and at the database.
"""

import psycopg
import pytest

from tests.test_api import client  # noqa: F401

CASINGS = ["moonlitwaffle", "MoonlitWaffle", "MOONLITWAFFLE", "mOONLITwAFFLE", " MoonlitWaffle "]


def _usernames(conn):
    return [r[0] for r in conn.execute("SELECT lastfm_username FROM users ORDER BY 1")]


def test_every_casing_of_a_new_name_joins_one_account(client, conn, monkeypatch):  # noqa: F811
    from app import lastfm

    monkeypatch.setattr(lastfm, "getrecents", lambda *a, **k: ([], 1))
    monkeypatch.setattr(lastfm, "get_loved_tracks", lambda *a, **k: [])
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
    monkeypatch.setattr(
        lastfm,
        "get_loved_tracks",
        lambda *a, **k: pytest.fail("get_loved_tracks must not run for unknown usernames"),
    )
    for name in CASINGS:
        assert client.post(f"/sync/{name}").status_code == 404
        assert client.get(f"/sync/{name}/status").status_code == 404
        assert client.get(f"/analytics/{name}/streaks").status_code == 404
        assert client.get(f"/analytics/alice/compatibility/{name}").status_code == 404
        assert client.get(f"/analytics/{name}/compatibility/alice").status_code == 404

    assert set(asked) == {"moonlitwaffle"}
    assert _usernames(conn) == ["alice"]


def test_database_rejects_a_username_with_capitals(conn):
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO users (lastfm_username) VALUES ('MoonlitWaffle')")
