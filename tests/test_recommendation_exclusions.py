"""Regression tests for recommendation exclusions, case folding, deduplication, and peer picks."""

from datetime import datetime, timedelta, timezone

import pytest
from psycopg.rows import dict_row

from app.queries import recommend as qrec
from app.queries import sync as qsync

_BASE = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)


class _Seeder:
    def __init__(self, conn):
        self.conn, self._seq = conn, 0

    def user(self, name: str, synced: bool = True) -> int:
        with self.conn.cursor() as raw:
            uid = qsync.create_user(raw, name)
            if synced:
                qsync.update_last_synced(raw, uid, _BASE)
        return uid

    def play(self, uid: int, artist: str, track: str, days=1, times=None) -> None:
        if times is not None:
            stamps = [_BASE + timedelta(days=d, hours=h, minutes=m) for d, h, m in times]
        else:
            ds = range(days) if isinstance(days, int) else days
            stamps = []
            for d in ds:
                self._seq += 1
                stamps.append(_BASE + timedelta(days=d, seconds=self._seq))
        with self.conn.cursor() as raw:
            for dt in stamps:
                qsync.insert_scrobble(
                    raw, uid, {"artist": artist, "name": track, "album": None, "uts": int(dt.timestamp())}
                )

    def plays(self, uid: int, artist: str, count: int, prefix: str = "P") -> None:
        for i in range(count):
            self.play(uid, artist, f"{prefix} {i}")

    def top(self, artist: str, *tracks) -> None:
        with self.conn.cursor() as raw:
            for idx, item in enumerate(tracks, start=1):
                name, rank = item if isinstance(item, tuple) else (item, idx)
                qrec.insert_top_track(raw, artist, name, rank)

    def rec(self, uid: int, artist: str, score: float, rank: int) -> None:
        with self.conn.cursor() as raw:
            raw.execute(
                "INSERT INTO recommendations (user_id, artist_name, score, rank) VALUES (%s, %s, %s, %s)",
                (uid, artist, score, rank),
            )

    def feedback(self, uid: int, artist: str, verdict: str) -> None:
        with self.conn.cursor() as raw:
            qrec.set_feedback(raw, uid, artist, verdict)

    def commit(self) -> None:
        self.conn.commit()


@pytest.fixture
def cur(conn):
    with conn.cursor(row_factory=dict_row) as c:
        yield c


@pytest.fixture
def seed(conn):
    return _Seeder(conn)


def test_cached_recs_and_gateway_exclusions_and_case_folding(conn, cur, seed):
    alice, bob = seed.user("alice", False), seed.user("bob", False)
    for row in [
        ("Played Later", 0.95, 1), ("Blocked Artist", 0.90, 2),
        ("Charli XCX", 0.85, 3), ("charli xcx", 0.70, 4), ("FKA twigs", 0.80, 5),
    ]:
        seed.rec(alice, *row)
    seed.play(alice, "played later", "Some Song")
    seed.feedback(alice, "BLOCKED ARTIST", "block")
    seed.feedback(alice, "charli xcx", "seed")
    seed.play(bob, "FKA twigs", "Bob Track")
    seed.feedback(bob, "Charli XCX", "block")
    seed.top("Played Later", "P1")
    seed.top("Blocked Artist", "B1")
    seed.top("charli xcx", ("", 0), ("von dutch", 1), ("360", 3), ("Sympathy", 5))
    seed.top("Charli XCX", ("Von Dutch", 1), ("Apple", 4))
    seed.top("CHARLI XCX", ("VON DUTCH", 2))
    seed.top("fka twigs", ("Cellophane", 1), ("Water Me", 2))
    seed.top("FKA TWIGS", ("Two Weeks", 1), ("Papi Pacify", 2))
    seed.commit()

    artists = qrec.get_recommendations(cur, alice)
    assert [(r["artist_name"], r["rank"]) for r in artists] == [("Charli XCX", 3), ("FKA twigs", 5)]
    assert [r["score"] for r in artists] == [pytest.approx(0.85), pytest.approx(0.80)]
    with conn.cursor() as raw:  # tuple cursor contract for sync_service._widen_candidate_pool
        assert [(a, r) for a, _, r in qrec.get_recommendations(raw, alice)] == [
            ("Charli XCX", 3), ("FKA twigs", 5),
        ]
    gateway = qrec.get_song_recs_discovery(cur, alice)
    charli = [r for r in gateway if r["artist_name"] == "Charli XCX"]
    twigs = [r for r in gateway if r["artist_name"] == "FKA twigs"]
    assert [r["track_name"] for r in charli] == ["Von Dutch", "360", "Apple"]
    assert charli[0]["artist_score"] == pytest.approx(0.85)
    assert len(twigs) == qrec.GATEWAY_TRACKS == len({r["track_name"].lower() for r in twigs})
    assert {r["artist_name"] for r in gateway} == {"Charli XCX", "FKA twigs"}


def test_favorite_songs_exclude_blocked_fold_casing_and_dedupe_variants(cur, seed):
    alice, bob, carol = seed.user("alice", False), seed.user("bob"), seed.user("carol")
    seed.plays(alice, "Radiohead", 5)
    seed.play(alice, "radiohead", "LET DOWN")
    seed.plays(alice, "Blocked Fav", 8, "S")
    seed.feedback(alice, "blocked fav", "block")
    seed.play(alice, "Other Artist", "Paranoid Android")  # same title on other artist must not exclude
    seed.play(bob, "Radiohead", "Paranoid Android")
    seed.feedback(bob, "Radiohead", "block")
    for voter in (bob, carol):
        seed.play(voter, "blocked fav", "Peer Cut", days=2)  # blocked fav excludes peers too
    seed.top("Blocked Fav", "Hidden")
    seed.top("radiohead", ("", 0), ("paranoid android", 2), ("Karma Police", 4))
    seed.top("Radiohead", ("Let Down", 1), ("Paranoid Android", 2), ("No Surprises", 5))
    seed.top("RADIOHEAD", ("let down", 1), ("PARANOID ANDROID", 3))
    seed.commit()

    rows = qrec.get_song_recs_favorites(cur, alice)
    assert [(r["artist_name"], r["track_name"], r["your_artist_plays"]) for r in rows] == [
        ("Radiohead", "Paranoid Android", 6), ("Radiohead", "Karma Police", 6),
    ]


def test_favorite_songs_preserve_limits_round_robin_and_15th_slot(cur, seed):
    alice, bob, carol = seed.user("alice"), seed.user("bob"), seed.user("carol")
    seed.plays(alice, "Blocked Top", 30, "B")
    seed.feedback(alice, "BLOCKED TOP", "block")
    seed.top("Blocked Top", "Blocked Cut")
    seed.plays(alice, "Artist 01", 15)
    seed.plays(alice, "artist 01", 5, "L")  # folded into 1 slot so Artist 15 fits, Artist 16 does not
    for i in range(2, 17):
        seed.plays(alice, f"Artist {i:02d}", 21 - i)
    for i in range(1, 17):
        if i != 2:  # Artist 02 has no globals; peer pick fills slot 1
            seed.top(f"ARTIST {i:02d}", f"Cut {i:02d}-1", f"Cut {i:02d}-2", f"Cut {i:02d}-3")
    for voter in (bob, carol):
        for i in (1, 2, 16):
            seed.play(voter, f"Artist {i:02d}", f"Peer {i:02d}", days=2)
    seed.commit()

    rows = qrec.get_song_recs_favorites(cur, alice)
    assert len(rows) == 25 and rows[0]["your_artist_plays"] == 20
    assert {"Blocked Top", "Artist 16"}.isdisjoint({r["artist_name"] for r in rows})
    assert [(r["artist_name"], r["track_name"]) for r in rows[:15]] == [
        (f"Artist {i:02d}", "Peer 02" if i == 2 else f"Cut {i:02d}-1") for i in range(1, 16)
    ]
    assert [(r["artist_name"], r["track_name"]) for r in rows[15:]] == [
        ("Artist 01", "Peer 01"), *((f"Artist {i:02d}", f"Cut {i:02d}-2") for i in range(3, 12)),
    ]


@pytest.mark.parametrize(
    ("globals_", "played", "peers", "expected"),
    [
        pytest.param(["G1", "G2", "G3"], [], ["Peer A", "Peer B"], ["G1", "Peer A"], id="global-then-peer"),
        pytest.param(["G1", "G2"], [], [], ["G1", "G2"], id="fallback-second-global"),
        pytest.param(["G1"], [], ["Peer A"], ["G1", "Peer A"], id="single-global-plus-peer"),
        pytest.param(["G1"], ["G1"], ["Peer A", "Peer B"], ["Peer A"], id="all-globals-played-one-peer"),
        pytest.param([], [], ["Peer A", "Peer B"], ["Peer A"], id="no-globals-one-peer"),
        pytest.param([("", 0)], [], ["Peer A"], ["Peer A"], id="sentinel-only-allows-peer"),
    ],
)
def test_favorite_peer_slot_order_and_fallback(cur, seed, globals_, played, peers, expected):
    alice, bob, carol = seed.user("alice"), seed.user("bob"), seed.user("carol")
    seed.plays(alice, "Radiohead", 5)
    for t in played:
        seed.play(alice, "Radiohead", t)
    if globals_:
        seed.top("Radiohead", *globals_)
    for t in peers:
        for v in (bob, carol):
            seed.play(v, "Radiohead", t, days=2)
    seed.commit()
    assert [r["track_name"] for r in qrec.get_song_recs_favorites(cur, alice)] == expected


@pytest.mark.parametrize(
    ("voters", "alice_extra", "tz", "expected_second"),
    [
        pytest.param([("bob", True, [("radiohead", "Peer Cut", (0,)), ("RADIOHEAD", "peer cut", (1,))]), ("carol", True, [("Radiohead", "Peer Cut", (2, 3))])], None, "UTC", "Peer Cut", id="two-peers-casing-folded"),
        pytest.param([("bob", True, [("Radiohead", "Peer Cut", [(0, 23, 59), (1, 0, 1)])]), ("carol", True, [("Radiohead", "Peer Cut", [(2, 23, 55), (3, 0, 5)])])], None, "America/New_York", "Peer Cut", id="utc-day-boundary"),
        pytest.param([("bob", True, [("Radiohead", "Peer Cut", range(6))])], None, "UTC", "G2", id="single-peer-rejected"),
        pytest.param([("bob", True, [("Radiohead", "Peer Cut", (0, 1))]), ("carol", True, [("Radiohead", "Peer Cut", [(0, 1, 0), (0, 12, 0), (0, 23, 59)])])], None, "UTC", "G2", id="same-utc-day-rejected"),
        pytest.param([("bob", True, [("Radiohead", "Peer Cut", (0, 1))]), ("seed:loyalist", True, [("Radiohead", "Peer Cut", (0, 1, 2))])], None, "UTC", "G2", id="seed-user-excluded"),
        pytest.param([("bob", True, [("Radiohead", "Peer Cut", (0, 1))]), ("carol", False, [("Radiohead", "Peer Cut", (0, 1, 2))])], None, "UTC", "G2", id="unfinished-profile-excluded"),
        pytest.param([("bob", True, [("Radiohead", "Peer Cut", (0, 1))]), ("carol", True, [("Radiohead", "Peer Cut", (0, 1))])], ("radiohead", "PEER CUT"), "UTC", "G2", id="played-by-user-excluded"),
        pytest.param([("bob", True, [("Radiohead", "g3", (0, 1, 2))]), ("carol", True, [("Radiohead", "G3", (0, 1, 2))])], None, "UTC", "G2", id="cached-top-track-excluded"),
        pytest.param([("bob", True, [("Radiohead", "", (0, 1))]), ("carol", True, [("Radiohead", "", (0, 1))])], None, "UTC", "G2", id="empty-track-excluded"),
    ],
)
def test_favorite_peer_eligibility(cur, seed, voters, alice_extra, tz, expected_second):
    alice = seed.user("alice")
    seed.plays(alice, "Radiohead", 5)
    if alice_extra:
        seed.play(alice, *alice_extra)
    seed.top("Radiohead", "G1", "G2", "G3")
    for uname, synced, entries in voters:
        uid = seed.user(uname, synced)
        for artist, track, when in entries:
            seed.play(uid, artist, track, times=when if isinstance(when, list) else None, days=when if not isinstance(when, list) else 1)
    seed.commit()
    cur.execute("SELECT set_config('TimeZone', %s, true)", (tz,))
    # which casing wins a tie depends on the server's collation, so fold it
    names = [r["track_name"].lower() for r in qrec.get_song_recs_favorites(cur, alice)]
    assert names == ["g1", expected_second.lower()]


@pytest.mark.parametrize(
    ("votes", "expected"),
    [
        pytest.param({"Broad": [2, 2, 2], "Deep": [5, 5]}, "Broad", id="more-listeners-wins"),
        pytest.param({"Noisy": [2, 2, 1, 1, 1], "Solid": [3, 3]}, "Solid", id="one-day-voters-ignored"),
        pytest.param({"Obsessed": [20, 2], "Balanced": [4, 4]}, "Balanced", id="five-day-cap"),
        pytest.param({"Beta Cut": [10, 3], "Alpha Cut": [5, 3]}, "Alpha Cut", id="deterministic-tie-break"),
    ],
)
def test_favorite_peer_ranking_cap_and_ties(cur, seed, votes, expected):
    alice = seed.user("alice")
    seed.plays(alice, "Radiohead", 5)
    seed.top("Radiohead", "G1", "G2")
    voters = [seed.user(f"u{i}") for i in range(max(len(v) for v in votes.values()))]
    for track, counts in votes.items():
        for voter, count in zip(voters, counts):
            seed.play(voter, "Radiohead", track, days=count)
    seed.commit()
    assert [r["track_name"] for r in qrec.get_song_recs_favorites(cur, alice)] == ["G1", expected]


def test_missing_top_tracks_excludes_played_blocked_and_dedupes_casing(conn, seed):
    alice, bob, carol = seed.user("alice"), seed.user("bob"), seed.user("carol")
    for row in [("Rec Played", 0.9, 1), ("Rec Blocked", 0.8, 2), ("Rec Active", 0.7, 3), ("Rec Sentinel Cached", 0.6, 4), ("Shared Blocked", 0.5, 5)]:
        seed.rec(alice, *row)
    seed.rec(bob, "Shared Blocked", 0.9, 1)
    seed.play(alice, "rec played", "T1")
    seed.feedback(alice, "REC BLOCKED", "block")
    seed.feedback(alice, "shared blocked", "block")
    seed.top("rec sentinel cached", ("", 0))
    seed.plays(alice, "Case Folded", 4)
    seed.play(alice, "case folded", "Lower")
    seed.play(bob, "case folded", "Bob")
    seed.play(carol, "Case Folded", "Carol")
    seed.play(bob, "Cached Upper", "S1")
    seed.top("CACHED UPPER", "Hit")
    # Blocked fav (25), 13 favs (19..7), Case Folded (5), Fav 14 (3 -> 15th), Outside (2 -> 16th), Rec Played (1 -> 17th).
    seed.plays(alice, "Blocked Fav", 25, "B")
    seed.feedback(alice, "blocked fav", "block")
    for i in range(1, 14):
        seed.plays(alice, f"Fav {i:02d}", 20 - i, "S")
    seed.plays(alice, "Fav 14", 3, "S")
    seed.plays(alice, "Outside Top 15", 2, "O")
    seed.commit()

    with conn.cursor() as raw:
        missing = qrec.get_artists_missing_top_tracks(raw)
    assert all(len(row) == 1 for row in missing)
    names = [a for (a,) in missing]
    lowered = [n.lower() for n in names]
    assert len(names) == len(set(lowered))
    assert {"rec played", "rec blocked", "blocked fav", "rec sentinel cached", "cached upper", "outside top 15"}.isdisjoint(lowered)
    assert {"Rec Active", "Shared Blocked", "Case Folded", "Fav 14"}.issubset(names)


def test_recommendations_endpoint_applies_exclusions_and_preserves_shape(conn, db_url, monkeypatch, seed):
    pytest.importorskip("httpx", reason="fastapi's TestClient needs httpx")
    from fastapi.testclient import TestClient
    from app import db, sync_service
    from app.main import app

    monkeypatch.setattr(db, "DATABASE_URL", db_url)
    monkeypatch.setattr(sync_service, "start_scheduler", lambda: None)
    monkeypatch.setattr(sync_service, "ensure_fresh", lambda *a, **k: None)

    alice, bob, carol = seed.user("alice"), seed.user("bob"), seed.user("carol")
    for a, t in [("Radiohead", "CREEP"), ("Radiohead", "Idioteque"), ("radiohead", "Nude"), ("Played Rec", "Try It")]:
        seed.play(alice, a, t)
    seed.plays(alice, "Blocked Fav", 2, "T")
    seed.feedback(alice, "blocked fav", "block")
    seed.feedback(alice, "blocked rec", "block")
    for row in [("Played Rec", 0.9, 1), ("Blocked Rec", 0.8, 2), ("Fresh Rec", 0.7, 3)]:
        seed.rec(alice, *row)
    seed.top("RADIOHEAD", ("Creep", 1))
    seed.top("radiohead", ("Paranoid Android", 2), ("Karma Police", 3))
    for a, t in [("Blocked Fav", "Hidden Hit"), ("Played Rec", "Played Gateway"), ("Blocked Rec", "Blocked Gateway"), ("fresh rec", "Fresh Gateway")]:
        seed.top(a, t)
    for v in (bob, carol):
        seed.play(v, "Radiohead", "Jigsaw Falling Into Place", days=2)
    seed.commit()

    with TestClient(app) as client:
        resp = client.get("/analytics/alice/recommendations")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"artists", "songs_from_favorites", "songs_from_new_artists", "feedback"}
    assert [a["artist_name"] for a in body["artists"]] == ["Fresh Rec"]
    assert body["songs_from_new_artists"] == [
        {"artist_name": "Fresh Rec", "track_name": "Fresh Gateway", "artist_score": pytest.approx(0.7)}
    ]
    assert body["songs_from_favorites"] == [
        {"artist_name": "Radiohead", "track_name": "Paranoid Android", "your_artist_plays": 3},
        {"artist_name": "Played Rec", "track_name": "Played Gateway", "your_artist_plays": 1},
        {"artist_name": "Radiohead", "track_name": "Jigsaw Falling Into Place", "your_artist_plays": 3},
    ]
