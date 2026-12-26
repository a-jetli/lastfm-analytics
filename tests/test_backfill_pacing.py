"""every maintenance lookup is followed by the pause, whether or not it worked.
without it a rate limit turns the backlog into an unpaced burst of retries."""

from unittest.mock import MagicMock

import pytest

from app import lastfm, sync_service

NAMES = ["a", "b", "c"]

# backfill -> (work-list query to fill, its rows, the lookup it makes, a good reply)
LOOPS = {
    "durations": (sync_service._backfill_durations, "sync_queries.get_tracks_missing_durations",
                  [(n, "t") for n in NAMES], "get_track_info", 1000),
    "tags": (sync_service._backfill_artist_tags, "sync_queries.get_artists_missing_tags",
             [(n,) for n in NAMES], "get_artist_tags", [("rock", 100)]),
    "top tracks": (sync_service._backfill_top_tracks, "recommend_queries.get_artists_missing_top_tracks",
                   [(n,) for n in NAMES], "get_artist_top_tracks", ["t"]),
    "similars": (sync_service._widen_candidate_pool, "recommend_queries.get_artists_missing_similars",
                 NAMES, "get_similar_artists", ["x"]),
    "candidate tags": (sync_service._widen_candidate_pool, "recommend_queries.filter_unknown_artists",
                       NAMES, "get_artist_tags", [("rock", 100)]),
}


@pytest.mark.parametrize("fails", [True, False], ids=["lookup fails", "lookup works"])
@pytest.mark.parametrize("loop", LOOPS)
def test_every_lookup_is_followed_by_one_pause(monkeypatch, loop, fails):
    backfill, work_list, rows, lookup, reply = LOOPS[loop]
    events = []

    def call(*a, **kw):
        events.append("call")
        if fails:
            raise lastfm.LastfmError("Last.fm API error 29: Rate limit exceeded")
        return reply

    monkeypatch.setattr(sync_service, "db", MagicMock())
    monkeypatch.setattr(sync_service, "sync_queries", MagicMock())
    queries = MagicMock()
    queries.get_artists_missing_similars.return_value = []
    queries.filter_unknown_artists.return_value = []
    monkeypatch.setattr(sync_service, "recommend_queries", queries)
    module, name = work_list.split(".")
    getattr(getattr(sync_service, module), name).return_value = rows
    monkeypatch.setattr(lastfm, lookup, call)
    monkeypatch.setattr(sync_service.time, "sleep", lambda s: events.append(s))

    backfill()

    assert events == ["call", sync_service.PAGE_PAUSE_SECONDS] * len(NAMES)
