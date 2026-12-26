"""http-layer tests: status codes and hostile query strings.

not data correctness, which test_queries.py covers. this catches the router
contract: an unknown user is a 404 and not a 500, and junk in a query param
degrades instead of reaching postgres and blowing up.

sync is stubbed out. every read calls ensure_fresh and startup starts the
scheduler thread, both of which talk to Last.fm. real api calls here would be
slow, flaky and rate-limited against a single shared key.
"""

import csv
import io

import pytest

# TestClient is backed by httpx, a test-only tool deliberately kept out of
# requirements.txt. skip rather than error if it is missing.
pytest.importorskip("httpx", reason="fastapi's TestClient needs httpx")
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def client(db_url, alice, monkeypatch):
    from app import db, sync_service

    # get_connection() reads this module global per call, so pointing it at the
    # throwaway database is enough. the app need not have imported with it.
    monkeypatch.setattr(db, "DATABASE_URL", db_url)
    monkeypatch.setattr(sync_service, "start_scheduler", lambda: None)
    monkeypatch.setattr(sync_service, "ensure_fresh", lambda *a, **k: None)

    from app.main import app

    with TestClient(app) as c:
        yield c


ENDPOINTS = [
    "streaks",
    "discovery",
    "loyalty",
    "clock",
    "summary",
    "hours",
    "binges",
    "tag-shift",
    "recommendations",
    "highlights",
    "export.csv",
]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_known_user_returns_200(client, endpoint):
    assert client.get(f"/analytics/alice/{endpoint}").status_code == 200


def test_username_casing_uses_the_same_history_and_sync(client, monkeypatch):
    from app import lastfm

    def unexpected_fetch(*args, **kwargs):
        pytest.fail("An existing username must not be validated as a new user")

    monkeypatch.setattr(lastfm, "getrecents", unexpected_fetch)
    assert client.get("/analytics/ALICE/scrobbles").json() == client.get(
        "/analytics/alice/scrobbles"
    ).json()
    response = client.post("/sync/ALICE")
    assert response.status_code == 200
    assert response.json()["status"] == "refreshing"
    status = client.get("/sync/AlIcE/status")
    assert status.status_code == 200
    assert status.json()["scrobbles"] == 12


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_unknown_user_is_404_not_500(client, endpoint):
    r = client.get(f"/analytics/definitely-not-a-user/{endpoint}")
    assert r.status_code == 404
    assert "not joined" in r.json()["detail"]


def test_health_does_not_touch_the_database(client, monkeypatch):
    """/health is liveness only, on purpose. it has to stay green while postgres
    is unreachable, or a load balancer kills a healthy app over a db blip. the
    compose healthcheck depends on this."""
    from app import db

    monkeypatch.setattr(db, "DATABASE_URL", "postgresql://nope@127.0.0.1:1/nope")
    assert client.get("/health").status_code == 200


# --- hostile query parameters ------------------------------------------------


# every endpoint that buckets by day, week or month takes ?tz=. junk has to
# degrade on all of them, not just the clock: postgres raises on an unknown zone
# name, which would turn a bad ?tz= into a 500. _tz validates with zoneinfo.
TZ_AWARE = ["clock", "streaks", "discovery", "loyalty", "summary", "hours", "tag-shift"]


@pytest.mark.parametrize("endpoint", TZ_AWARE)
@pytest.mark.parametrize("tz", ["Mars/Phobos", "", "'; DROP TABLE users --", "UTC+9"])
def test_junk_timezone_falls_back_to_utc(client, endpoint, tz):
    url = f"/analytics/alice/{endpoint}"
    junk = client.get(url, params={"tz": tz})
    assert junk.status_code == 200
    assert junk.json() == client.get(url, params={"tz": "UTC"}).json()


@pytest.mark.parametrize("endpoint", TZ_AWARE)
def test_a_real_timezone_is_accepted(client, endpoint):
    # guards the plumbing: a missing tz param on the query function would be a
    # TypeError and a 500, which a utc-only test would never notice.
    r = client.get(f"/analytics/alice/{endpoint}", params={"tz": "America/New_York"})
    assert r.status_code == 200


def test_scrobbles_limit_is_clamped(client):
    body = client.get("/analytics/alice/scrobbles", params={"limit": 9999}).json()
    assert body["limit"] == 200


def test_negative_offset_is_clamped(client):
    body = client.get("/analytics/alice/scrobbles", params={"offset": -5}).json()
    assert body["offset"] == 0


@pytest.mark.parametrize(
    "search",
    [
        "date:2026-02-31",  # impossible date: must not reach the ::date cast
        "date:july",
        "month:13",
        "year:abc",
        "year:0",  # postgres has no year 0
        "year:99999999",
        "year:\u00b2",  # isdigit() says yes, int() says no
        "month:\u00b2",
        "artist:Guns N' Roses",  # shlex raises on this; the regex tokenizer must not
        "foo:bar",
        "'; DROP TABLE scrobbles; --",
        "%",  # bare LIKE wildcard
    ],
)
def test_malformed_search_does_not_500(client, search):
    r = client.get("/analytics/alice/scrobbles", params={"search": search})
    assert r.status_code == 200


def test_scrobbles_total_and_rows_agree_over_http(client):
    body = client.get("/analytics/alice/scrobbles", params={"limit": 200}).json()
    assert body["total"] == len(body["rows"]) == 12


def test_paging_reports_a_stable_total(client):
    # the total counts every match, not the page, so it must not change as you
    # page. that number is what disables Next.
    first = client.get("/analytics/alice/scrobbles", params={"limit": 5}).json()
    second = client.get("/analytics/alice/scrobbles", params={"limit": 5, "offset": 5}).json()
    assert first["total"] == second["total"] == 12
    assert len(second["rows"]) == 5


def test_artist_detail_requires_its_parameter(client):
    # ?name= has no default, so fastapi rejects the request outright
    assert client.get("/analytics/alice/artist").status_code == 422


def test_unknown_artist_detail_is_not_an_error(client):
    r = client.get("/analytics/alice/artist", params={"name": "Nobody At All"})
    assert r.status_code in (200, 404)


def test_highlights_over_http(client):
    body = client.get("/analytics/ALICE/highlights", params={"days": 30}).json()
    assert set(body) == {"tracks", "artists", "albums"}
    assert body["artists"][0]["artist_name"] == "Radiohead"
    assert body["artists"][0]["plays"] == 6
    assert body["albums"][0]["album_name"] == "The Record"
    assert client.get("/analytics/alice/highlights", params={"days": 0}).json() == body


@pytest.mark.parametrize("days,expected", [(7, 1), (30, 2), (90, 3), (182, 4), (365, 5), (0, 6)])
def test_scrobbles_exact_filters_and_selected_range(client, conn, alice, days, expected):
    for age in [1, 20, 60, 120, 300, 400]:
        conn.execute(
            """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
               VALUES (%s, 'Exact Artist', 'Exact Track', 'Exact Album',
                       now() - make_interval(days => %s))""", (alice, age),
        )
    conn.execute(
        """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
           VALUES (%s, 'Other Artist', 'Exact Track', 'Exact Album', now()),
                  (%s, 'Exact Artist Extra', 'Exact Track Extra', 'Exact Album Extra', now())""",
        (alice, alice),
    )
    conn.commit()
    for name in [None, "track", "album"]:
        params = dict(artist="EXACT ARTIST", days=days, limit=1, offset=0)
        if name:
            params[name] = "Exact " + name.title()
        response = client.get("/analytics/alice/scrobbles", params=params)
        assert response.status_code == 200
        body = response.json()
        assert body["total"] == expected
        assert len(body["rows"]) == 1
        assert body["rows"][0]["artist_name"] == "Exact Artist"


def test_csv_exports_all_plays_and_quotes_names(client, conn, alice, monkeypatch):
    from app import sync_service

    def unexpected_sync(*args, **kwargs):
        pytest.fail("Exporting stored history must not start a sync")

    monkeypatch.setattr(sync_service, "ensure_fresh", unexpected_sync)
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
               VALUES (%s, %s, %s, %s, now() - interval '2 years')""",
            (alice, "Björk, guest", 'Title "one"\nPart two', "Álbum"),
        )
        # Beyond the history endpoint's 200-row cap, including repeat listens.
        cur.execute(
            """INSERT INTO scrobbles (user_id, artist_name, track_name, listened_at)
               SELECT %s, 'Repeat Artist', 'Repeat Song',
                      now() - make_interval(secs => n)
               FROM generate_series(1, 205) AS n""", (alice,),
        )
        cur.execute("INSERT INTO users (lastfm_username) VALUES ('bob') RETURNING id")
        other_id = cur.fetchone()[0]
        cur.execute(
            """INSERT INTO scrobbles (user_id, artist_name, track_name, listened_at)
               VALUES (%s, 'Other user', 'Private to other history', now())""", (other_id,),
        )
    conn.commit()
    response = client.get("/analytics/ALICE/export.csv", params={"search": "no match", "days": 30})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    assert "alice-scrobbles.csv" in response.headers["content-disposition"]
    reader = csv.DictReader(io.StringIO(response.content.decode("utf-8-sig")))
    assert reader.fieldnames == ["listened_at", "title", "artist", "album"]
    rows = list(reader)
    assert len(rows) == 218
    assert rows[0]["title"] == 'Title "one"\nPart two'
    assert rows[0]["artist"] == "Björk, guest"
    assert rows[0]["album"] == "Álbum"
    assert all(row["listened_at"].endswith("Z") for row in rows)
    assert sum(row["title"] == "Repeat Song" for row in rows) == 205
    assert all(row["artist"] != "Other user" for row in rows)
    assert any(row["album"] == "" for row in rows)


def test_empty_account_exports_header(client, conn):
    conn.execute("INSERT INTO users (lastfm_username) VALUES ('empty')")
    conn.commit()
    response = client.get("/analytics/empty/export.csv")
    assert list(csv.reader(io.StringIO(response.content.decode("utf-8-sig")))) == [
        ["listened_at", "title", "artist", "album"]
    ]
