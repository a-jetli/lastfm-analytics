from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from app import db, lastfm, sync_service
from app.queries import recommend as qrec
from app.queries import sync as qsync


def _add_plays(cur, user_id: int, artist: str, count: int, when: datetime) -> None:
    ts = int(when.timestamp())
    for i in range(count):
        qsync.insert_scrobble(cur, user_id, {"artist": artist, "name": f"{artist} {i}", "album": None, "uts": ts + i * 60})


def _wire_fake_lastfm(db_url, monkeypatch, similar_fn, tags_fn):
    sim_calls, tag_calls = [], []
    monkeypatch.setattr(db, "DATABASE_URL", db_url)
    monkeypatch.setattr(sync_service, "PAGE_PAUSE_SECONDS", 0)
    monkeypatch.setattr(lastfm, "get_similar_artists", lambda a, limit=10: (sim_calls.append(a), similar_fn(a, limit))[1])
    monkeypatch.setattr(lastfm, "get_artist_tags", lambda a: (tag_calls.append(a), tags_fn(a))[1])
    return sim_calls, tag_calls


def test_similars_table_wants_lowercase_keys_and_at_most_ten_names(conn):
    with conn.cursor() as cur, conn.transaction():
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            cur.execute("INSERT INTO artist_similars VALUES (%s, %s)", ("Radiohead", ["A"]))
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            cur.execute("INSERT INTO artist_similars VALUES (%s, %s)", ("radiohead", [str(i) for i in range(11)]))
        cur.execute("INSERT INTO artist_similars VALUES (%s, %s::text[])", ("empty", []))
        cur.execute("SELECT artist_name, names FROM artist_similars")
        assert cur.fetchall() == [("empty", [])]


def test_recent_top_10_unblocked_and_explicit_seeds_with_full_recs(db_url, conn, monkeypatch):
    latest = datetime(2025, 8, 15, 12, 0, tzinfo=timezone.utc)
    with conn.cursor() as cur:
        user_id = qsync.create_user(cur, "u1")
        for i in range(sync_service.RECOMMEND_TOP_N):
            cur.execute("INSERT INTO recommendations (user_id, artist_name, score, rank) VALUES (%s, %s, %s, %s)", (user_id, f"Existing {i}", 0.9 - i * 0.01, i + 1))
        _add_plays(cur, user_id, "Ancient Fav", 50, latest - timedelta(days=35))
        _add_plays(cur, user_id, "Blocked Top", 25, latest - timedelta(days=2))
        qrec.set_feedback(cur, user_id, "blocked top", "block")
        for i in range(1, 9):
            _add_plays(cur, user_id, f"Rec{i:02d}", 5, latest - timedelta(days=i - 1))
        for name, days in (("TieB", 1), ("TieA", 2), ("TieC", 3)):
            _add_plays(cur, user_id, name, 2, latest - timedelta(days=days))
        qrec.set_feedback(cur, user_id, "Typed Unplayed", "seed")
        qrec.set_feedback(cur, user_id, "Empty Seed", "seed")
        qsync.insert_artist_tag(cur, "Already Tagged", "electronic", 100)
    conn.commit()

    def fake_similar(artist, _limit):
        if artist.lower() == "empty seed":
            return []
        if artist.lower() == "typed unplayed":
            return ["Sim First", "Already Tagged", "Rec01", *(f"Extra {i:02d}" for i in range(4, 13))]
        return [f"Like {artist}"]

    sim_calls, tag_calls = _wire_fake_lastfm(db_url, monkeypatch, fake_similar, lambda _a: [("indie", 80)])
    sync_service._widen_candidate_pool()

    assert {n.lower() for n in sim_calls} == {*(f"rec{i:02d}" for i in range(1, 9)), "tiea", "tieb", "typed unplayed", "empty seed"}
    assert set(tag_calls) & {"Typed Unplayed", "Empty Seed", "Already Tagged", "Rec01", "Extra 11", "Extra 12"} == set()
    assert {"Sim First", "Extra 10"} <= set(tag_calls)

    conn.rollback()
    with conn.cursor() as cur:
        cur.execute("SELECT artist_name, names FROM artist_similars WHERE artist_name IN ('typed unplayed', 'empty seed')")
        rows = dict(cur.fetchall())
    assert rows == {"empty seed": [], "typed unplayed": ["Sim First", "Already Tagged", "Rec01", *(f"Extra {i:02d}" for i in range(4, 11))]}

    sim_calls.clear(); tag_calls.clear()
    sync_service._widen_candidate_pool()
    assert sim_calls == [] and tag_calls == []


def test_shared_cache_across_two_users_and_reseed_reuse(db_url, conn, alice, monkeypatch):
    with conn.cursor() as cur:
        qrec.set_feedback(cur, alice, "Portishead", "seed")
    conn.commit()

    sim_map = {
        "radiohead": ["Thom Yorke", "Atoms for Peace"],
        "boygenius": ["Phoebe Bridgers"],
        "nobody": [],
        "portishead": ["Massive Attack", "Thom Yorke"],
        "björk": ["Portishead", "FKA twigs", "Thom Yorke"],
    }
    sim_calls, tag_calls = _wire_fake_lastfm(db_url, monkeypatch, lambda a, _: sim_map[a.lower()], lambda _: [("art pop", 90)])

    sync_service._widen_candidate_pool()
    assert {n.lower() for n in sim_calls} == {"radiohead", "boygenius", "nobody", "portishead"}
    assert sorted(tag_calls) == ["Atoms for Peace", "Massive Attack", "Phoebe Bridgers", "Thom Yorke"]

    with conn.cursor() as cur:
        bob = qsync.create_user(cur, "bob")
        bob_latest = datetime(2026, 2, 10, 12, 0, tzinfo=timezone.utc)
        _add_plays(cur, bob, "RADIOHEAD", 4, bob_latest)
        _add_plays(cur, bob, "Björk", 3, bob_latest - timedelta(days=5))
        qrec.set_feedback(cur, bob, "PORTISHEAD", "seed")
        qrec.clear_feedback(cur, alice, "Portishead")
        qrec.set_feedback(cur, alice, "portishead", "seed")
    conn.commit()

    sim_calls.clear(); tag_calls.clear()
    sync_service._widen_candidate_pool()
    assert [n.lower() for n in sim_calls] == ["björk"]
    assert sorted(tag_calls) == ["FKA twigs", "Portishead"]


def test_retries_transient_similar_and_tag_failures(db_url, conn, monkeypatch):
    with conn.cursor() as cur:
        user_id = qsync.create_user(cur, "u2")
        qrec.set_feedback(cur, user_id, "Flaky Seed", "seed")
        qrec.set_feedback(cur, user_id, "Good Seed", "seed")
    conn.commit()

    fail_sim, fail_tag = {"flaky seed"}, {"flaky cand"}

    def fake_similar(artist, _limit):
        if artist.lower() in fail_sim:
            raise lastfm.LastfmError("503")
        return ["Tagged Ok", "Flaky Cand", "Empty Cand"] if artist.lower() == "good seed" else ["Recovered Cand"]

    def fake_tags(artist):
        if artist.lower() in fail_tag:
            raise lastfm.LastfmError("timeout")
        return [] if artist.lower() == "empty cand" else [("shoegaze", 100)]

    sim_calls, tag_calls = _wire_fake_lastfm(db_url, monkeypatch, fake_similar, fake_tags)
    sync_service._widen_candidate_pool()
    assert {n.lower() for n in sim_calls} == {"flaky seed", "good seed"}

    fail_sim.clear(); fail_tag.clear(); sim_calls.clear(); tag_calls.clear()
    sync_service._widen_candidate_pool()
    assert [n.lower() for n in sim_calls] == ["flaky seed"]
    assert sorted(tag_calls) == ["Flaky Cand", "Recovered Cand"]

    sim_calls.clear(); tag_calls.clear()
    sync_service._widen_candidate_pool()
    assert sim_calls == [] and tag_calls == []
