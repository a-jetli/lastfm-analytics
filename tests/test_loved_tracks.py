"""loved-tracks storage, weekly Monday-UTC gating, manual-only triggers, and client parsing."""

import json
import threading
import time

import pytest
import requests

pytest.importorskip("httpx", reason="fastapi's TestClient needs httpx")
from fastapi.testclient import TestClient  # noqa: E402

from app import db, lastfm, sync_service


def _resp(status: int, body: object) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r.url = lastfm.BASE_URL
    r._content = (body if isinstance(body, str) else json.dumps(body)).encode()
    return r


def _loves(conn, user_id: int):
    conn.rollback()
    return conn.execute(
        "SELECT artist_name, track_name FROM loved_tracks WHERE user_id = %s ORDER BY 1, 2",
        (user_id,),
    ).fetchall()


def _wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.02)


@pytest.fixture
def sync_client(db_url, conn, monkeypatch):
    def no_live_http(*args, **kwargs):
        pytest.fail("Tests must not make live HTTP requests")

    monkeypatch.setattr(requests, "get", no_live_http)
    monkeypatch.setattr(db, "DATABASE_URL", db_url)
    monkeypatch.setattr(sync_service, "start_scheduler", lambda: None)
    monkeypatch.setattr(sync_service, "_backfill_durations", lambda *a: None)
    monkeypatch.setattr(sync_service, "_backfill_artist_tags", lambda *a: None)
    monkeypatch.setattr(lastfm, "getrecents", lambda *a, **k: ([], 1))
    monkeypatch.setattr(lastfm, "get_loved_tracks", lambda *a, **k: [])

    from app.main import app

    with TestClient(app) as client:
        yield client


def test_deleting_a_user_deletes_their_loved_tracks(conn):
    uid = conn.execute("INSERT INTO users (lastfm_username) VALUES ('u') RETURNING id").fetchone()[0]
    conn.execute("INSERT INTO loved_tracks VALUES (%s, 'A', 'T')", (uid,))
    conn.execute("DELETE FROM users WHERE id = %s", (uid,))
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM loved_tracks WHERE user_id = %s", (uid,)).fetchone()[0] == 0


def test_get_loved_tracks_client_parsing_and_errors(monkeypatch):
    seen = []
    many = [{"name": f"T{i}", "artist": {"name": f"A{i}"}} for i in range(30)]

    def fake_get(url, params=None, **kwargs):
        seen.append(params)
        return _resp(200, {"lovedtracks": {"track": many}})

    monkeypatch.setattr(requests, "get", fake_get)
    res = lastfm.get_loved_tracks("alice")
    assert seen == [{
        "method": "user.getLovedTracks",
        "user": "alice",
        "limit": 25,
        "page": 1,
        "api_key": lastfm.API_KEY,
        "format": "json",
    }]
    assert len(res) == 25 and res[0] == ("A0", "T0") and res[-1] == ("A24", "T24")

    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _resp(200, {"lovedtracks": {"track": {"name": "Creep", "artist": {"name": "Radiohead"}}}}),
    )
    assert lastfm.get_loved_tracks("alice") == [("Radiohead", "Creep")]

    monkeypatch.setattr(
        requests, "get", lambda *a, **k: _resp(200, {"lovedtracks": {"@attr": {"total": "0"}}})
    )
    assert lastfm.get_loved_tracks("alice") == []

    monkeypatch.setattr(
        requests, "get", lambda *a, **k: _resp(404, {"error": 6, "message": "User not found"})
    )
    with pytest.raises(lastfm.LastfmUserNotFound):
        lastfm.get_loved_tracks("ghost")

    bad_replies = [
        (500, {"error": 8}),
        (200, {"error": 29}),
        (200, {}),
        (200, {"lovedtracks": {"track": [{"name": "S", "artist": "bad"}]}}),
    ]
    for status, body in bad_replies:
        monkeypatch.setattr(requests, "get", lambda *a, s=status, b=body, **k: _resp(s, b))
        with pytest.raises((requests.HTTPError, lastfm.LastfmError)):
            lastfm.get_loved_tracks("alice")


def test_manual_vs_auto_triggers_and_monday_utc_boundary(sync_client, conn, alice, monkeypatch):
    calls = []
    current = [("Radiohead", "Creep"), ("Radiohead", "Creep")]

    def fake_loves(username, limit=25):
        calls.append((username, limit))
        return list(current)

    monkeypatch.setattr(lastfm, "get_loved_tracks", fake_loves)

    # automatic read, new-user comparison, and maintenance pass never fetch loves
    assert sync_client.get("/analytics/alice/highlights").status_code == 200
    assert sync_client.get("/analytics/alice/compatibility/newfriend").status_code == 200
    _wait_until(lambda: not sync_service.is_syncing(alice))
    conn.execute("UPDATE users SET last_synced_at = now() - interval '2 days'")
    conn.commit()
    sync_service._sync_all_stale()
    assert calls == []

    # first manual POST fetches; second in the same week skips
    assert sync_client.post("/sync/ALICE").status_code == 200
    assert calls == [("alice", 25)]
    assert _loves(conn, alice) == [("Radiohead", "Creep")]
    assert sync_client.post("/sync/alice").status_code == 200
    assert calls == [("alice", 25)]

    # Monday 00:00:00 UTC is same week (skip); Sunday 23:59:59 UTC is prior week (refetch)
    current = [("Portishead", "Roads")]
    conn.execute(
        "UPDATE users SET loves_synced_at = date_trunc('week', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' WHERE id = %s",
        (alice,),
    )
    conn.commit()
    assert sync_client.post("/sync/alice").status_code == 200
    assert len(calls) == 1

    conn.execute(
        "UPDATE users SET loves_synced_at = (date_trunc('week', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') - interval '1 second' WHERE id = %s",
        (alice,),
    )
    conn.commit()
    assert sync_client.post("/sync/alice").status_code == 200
    assert len(calls) == 2
    assert _loves(conn, alice) == [("Portishead", "Roads")]

    # valid empty reply clears old rows and still caches for the week
    current = []
    conn.execute("UPDATE users SET loves_synced_at = loves_synced_at - interval '7 days' WHERE id = %s", (alice,))
    conn.commit()
    assert sync_client.post("/sync/alice").status_code == 200
    assert _loves(conn, alice) == []
    assert len(calls) == 3
    assert sync_client.post("/sync/alice").status_code == 200
    assert len(calls) == 3


def test_manual_during_auto_sync_concurrency_failures_and_budget(sync_client, conn, alice, monkeypatch):
    in_auto = threading.Event()
    release_auto = threading.Event()
    in_loves = threading.Event()
    release_loves = threading.Event()
    calls = []
    monkeypatch.setattr(sync_service, "WAIT_BUDGET_SECONDS", 0.2)

    def auto_recents(*args, **kwargs):
        in_auto.set()
        release_auto.wait(timeout=5)
        raise requests.ConnectionError("late failure")

    def initial_loves(username, limit=25):
        calls.append(username)
        return [("Broadcast", "Papercuts")]

    monkeypatch.setattr(lastfm, "getrecents", auto_recents)
    monkeypatch.setattr(lastfm, "get_loved_tracks", initial_loves)
    try:
        assert sync_client.get("/analytics/alice/highlights").status_code == 200
        assert in_auto.wait(timeout=2)
        t0 = time.monotonic()
        assert sync_client.post("/sync/alice").status_code == 200
        assert time.monotonic() - t0 < 1.0
        assert calls == ["alice"]
        assert _loves(conn, alice) == [("Broadcast", "Papercuts")]
    finally:
        release_auto.set()
        _wait_until(lambda: not sync_service.is_syncing(alice))

    # late scrobble failure did not invalidate this week's loves cache
    monkeypatch.setattr(lastfm, "getrecents", lambda *a, **k: ([], 1))
    assert sync_client.post("/sync/alice").status_code == 200
    assert calls == ["alice"]

    # failed loves fetch preserves old rows and allows a retry
    def failing_loves(*args, **kwargs):
        raise lastfm.LastfmError("temporary blip")

    conn.execute("UPDATE users SET loves_synced_at = NULL WHERE id = %s", (alice,))
    conn.commit()
    monkeypatch.setattr(lastfm, "get_loved_tracks", failing_loves)
    assert sync_client.post("/sync/alice").status_code == 200
    assert _loves(conn, alice) == [("Broadcast", "Papercuts")]

    # concurrent manual refreshes dedupe via DB advisory lock and respect wait budget
    def slow_loves(username, limit=25):
        calls.append(username)
        in_loves.set()
        release_loves.wait(timeout=5)
        return [("Aphex Twin", "Xtal")]

    monkeypatch.setattr(lastfm, "get_loved_tracks", slow_loves)
    try:
        t1 = threading.Thread(target=sync_service.join, args=("alice",), kwargs={"force": True, "wait": True})
        t2 = threading.Thread(target=sync_service.join, args=("alice",), kwargs={"force": True, "wait": True})
        t0 = time.monotonic()
        t1.start()
        assert in_loves.wait(timeout=2)
        t2.start()
        t1.join(timeout=2)
        t2.join(timeout=2)
        assert time.monotonic() - t0 < 1.0
        assert calls == ["alice", "alice"]
    finally:
        release_loves.set()

    _wait_until(lambda: _loves(conn, alice) == [("Aphex Twin", "Xtal")])
