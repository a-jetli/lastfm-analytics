"""End-to-end tests for blended, loved-aware, diversified, seed-fallback artist ranking."""

from datetime import datetime, timedelta, timezone

import pytest

from app import db, sync_service
from app.queries import recommend as qrec
from app.queries import sync as qsync


def _scrobble(cur, user_id: int, artist: str, count: int, when: datetime) -> None:
    ts = int(when.timestamp())
    for i in range(count):
        qsync.insert_scrobble(
            cur, user_id, {"artist": artist, "name": f"{artist}-{ts}-{i}", "album": None, "uts": ts + i}
        )


def test_play_counts_recent_window_anchors_to_latest_play_and_folds_casing(conn):
    latest = datetime(2025, 1, 15, 12, 0, tzinfo=timezone.utc)
    with conn.cursor() as cur:
        uid = qsync.create_user(cur, "inactive")
        # latest is long past, so a window anchored to now would count nothing
        _scrobble(cur, uid, "RecentFav", 3, latest)
        _scrobble(cur, uid, "recentfav", 2, latest - timedelta(days=29))
        _scrobble(cur, uid, "RecentFav", 4, latest - timedelta(days=31))
        _scrobble(cur, uid, "OldFav", 10, latest - timedelta(days=45))
        rows = {a: (total, rec) for a, total, rec in qrec.get_user_play_counts(cur, uid)}
    assert rows["OldFav"] == (10.0, 0.0)
    assert rows["RecentFav"] == (9.0, 5.0)


def test_refresh_blends_recent_lifetime_loved_blocks_and_diversifies(db_url, conn, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", db_url)
    latest = datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc)

    with conn.cursor() as cur:
        uid = qsync.create_user(cur, "alice")
        # Lifetime rock, recent jazz shift, loved ambient artist, and heavy blocked metal artist.
        _scrobble(cur, uid, "OldRock", 80, latest - timedelta(days=120))
        _scrobble(cur, uid, "RecentJazz", 6, latest - timedelta(days=5))
        _scrobble(cur, uid, "AmbientAct", 10, latest - timedelta(days=60))
        _scrobble(cur, uid, "PlainFolk", 10, latest - timedelta(days=60))
        _scrobble(cur, uid, "BlockedMetal", 200, latest - timedelta(days=1))

        qrec.set_feedback(cur, uid, "blockedmetal", "block")
        qsync.replace_loved_tracks(
            cur,
            uid,
            [
                ("ambientact", "Loved One"),
                ("AmbientAct", "Loved Two"),
                ("BlockedMetal", "Ignored Love"),
            ],
        )

        # Every tag has 6 artists (1 played + 5 candidates), so idf is equal and
        # ranking reflects play history, recency, and loves rather than tag rarity.
        for artist, tag in [
            ("OLDROCK", "rock"),
            ("RecentJazz", "jazz"),
            ("AmbientAct", "ambient"),
            ("PlainFolk", "folk"),
            ("BlockedMetal", "metal"),
        ]:
            qsync.insert_artist_tag(cur, artist, tag, 100)
        for prefix, tag in [
            ("RockCand", "rock"),
            ("JazzCand", "jazz"),
            ("AmbientCand", "ambient"),
            ("FolkCand", "folk"),
            ("MetalCand", "metal"),
        ]:
            for i in range(5):
                qsync.insert_artist_tag(cur, f"{prefix}{i:02d}", tag, 100)
    conn.commit()

    sync_service._refresh_recommendations()

    conn.rollback()
    with conn.cursor() as cur:
        recs = qrec.get_recommendations(cur, uid)

    names = [artist for artist, _, _ in recs]
    scores = {artist: score for artist, score, _ in recs}
    assert len(recs) == sync_service.RECOMMEND_TOP_N
    # Played and blocked artists never appear, and blocked metal does not steer taste.
    assert not any(n.startswith("MetalCand") for n in names)
    assert {"oldrock", "recentjazz", "ambientact", "plainfolk", "blockedmetal"}.isdisjoint(
        {n.lower() for n in names}
    )
    def best(prefix):
        return max(score for n, score in scores.items() if n.startswith(prefix))

    def first(prefix):
        return next(i for i, n in enumerate(names) if n.startswith(prefix))

    # Recent jazz outscores heavier lifetime rock, which outscores lighter clusters.
    assert best("JazzCand") > best("RockCand") > best("AmbientCand")
    # Diversified: rock breaks into the top 3 instead of five jazz in a row.
    assert first("JazzCand") == 0
    assert first("RockCand") < 3
    # Loved ambient artist outranks equal-play unloved folk artist.
    assert best("AmbientCand") > best("FolkCand")
    assert first("AmbientCand") < first("FolkCand")


def test_refresh_untagged_typed_seed_uses_cached_similars_and_exclusions(db_url, conn, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", db_url)
    latest = datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc)

    with conn.cursor() as cur:
        uid = qsync.create_user(cur, "bob")
        _scrobble(cur, uid, "PlayedRock", 25, latest)
        qsync.insert_artist_tag(cur, "PlayedRock", "rock", 100)
        for i in range(5):
            qsync.insert_artist_tag(cur, f"RockPeer{i}", "rock", 100)

        # Typed seed has only a sentinel tag (no usable tags in artist_tags_clean).
        qsync.insert_artist_tag(cur, "NoTagSeed", "", 0)
        qrec.set_feedback(cur, uid, "NoTagSeed", "seed")
        qrec.set_feedback(cur, uid, "BlockedSim", "block")

        # Cached similars: blocked, already played, tagged similar (drives backup vector),
        # unrelated tagged direct match, and completely untagged direct match.
        qrec.insert_artist_similars(
            cur,
            "NoTagSeed",
            ["BlockedSim", "playedrock", "TaggedSim", "PolkaDirect", "UntaggedDirect"],
        )
        qsync.insert_artist_tag(cur, "BlockedSim", "punk", 100)
        qsync.insert_artist_tag(cur, "PunkLeak", "punk", 100)
        qsync.insert_artist_tag(cur, "TaggedSim", "shoegaze", 100)
        qsync.insert_artist_tag(cur, "ShoegazeBackupPeer", "shoegaze", 100)
        qsync.insert_artist_tag(cur, "PolkaDirect", "polka", 100)
    conn.commit()

    sync_service._refresh_recommendations()

    conn.rollback()
    with conn.cursor() as cur:
        recs = qrec.get_recommendations(cur, uid)

    names = [artist for artist, _, _ in recs]
    assert "NoTagSeed" not in names
    assert "BlockedSim" not in names
    assert "PlayedRock" not in names
    assert "PunkLeak" not in names
    # Direct similars keep the seed's similar-list order, tagged or not, and each
    # outranks an artist reached only through the backup tag vector.
    order = [names.index(n) for n in ("TaggedSim", "PolkaDirect", "UntaggedDirect", "ShoegazeBackupPeer")]
    assert order == sorted(order)
    assert all(0.0 < score <= 1.0 for _, score, _ in recs)
