"""sql-layer tests against a real postgres. see conftest for how to run them.

these cover the three things that have actually broken here: artist name casing,
the utc vs local day boundary, and counts that disagree with the rows they claim
to count. expected values are worked out by hand from conftest.CORPUS, never by
running the query and pasting what it said.
"""

from datetime import date, datetime, timedelta, timezone

import pytest
from psycopg.rows import dict_row

from app.queries import analytics as q
from app.queries import sync as qsync
from tests.conftest import CORPUS_PLAYS, at


@pytest.fixture
def cur(conn):
    """dict_row cursor, what routers/analytics.py hands the query layer."""
    with conn.cursor(row_factory=dict_row) as c:
        yield c


def test_highlights_groups_casing_and_keeps_different_artists_separate(conn, cur, alice):
    conn.execute(
        """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
           VALUES (%s, 'RADIOHEAD', 'CREEP', 'pablo honey', %s),
                  (%s, 'Different artist', 'Creep', 'Pablo Honey', %s),
                  (%s, 'No album', 'Single', '', %s)""",
        (alice, at(7, 9), alice, at(7, 10), alice, at(7, 11)),
    )
    data = q.get_highlights(cur, alice)
    assert data["tracks"][0]["track_name"].lower() == "creep"
    assert data["tracks"][0]["artist_name"].lower() == "radiohead"
    assert data["tracks"][0]["plays"] == 2
    assert data["artists"][0]["plays"] == 7
    assert data["albums"][0]["album_name"] == "The Record"
    assert data["albums"][0]["plays"] == 5
    pablo = [r for r in data["albums"] if r["album_name"].lower() == "pablo honey"]
    assert sorted(r["plays"] for r in pablo) == [1, 2]
    assert all(r["album_name"] for r in data["albums"])


def test_highlights_windows_and_inclusive_boundary(conn, cur, alice):
    conn.execute(
        """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
           VALUES (%s, 'Older', 'Forty days ago', 'Older album', now() - interval '40 days'),
                  (%s, 'Older', 'Six months boundary', 'Older album', now() - interval '182 days'),
                  (%s, 'Older', 'Before six months', 'Older album', now() - interval '182 days 1 second')""",
        (alice, alice, alice),
    )
    assert sum(r["plays"] for r in q.get_highlights(cur, alice, 30)["artists"]) == 12
    assert sum(r["plays"] for r in q.get_highlights(cur, alice, 182)["artists"]) == 14
    assert sum(r["plays"] for r in q.get_highlights(cur, alice)["artists"]) == 15


def test_highlights_empty_window(conn, cur, alice):
    conn.execute("UPDATE scrobbles SET listened_at = listened_at - interval '2 years'")
    data = q.get_highlights(cur, alice, 30)
    assert data == {"tracks": [], "artists": [], "albums": []}


def test_highlights_returns_top_twenty_for_each_list(conn, cur, alice):
    conn.execute(
        """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
           SELECT %s, 'Artist ' || n, 'Track ' || n, 'Album ' || n,
                  now() - make_interval(secs => n)
           FROM generate_series(1, 25) AS n""", (alice,),
    )
    data = q.get_highlights(cur, alice)
    assert all(len(rows) == 20 for rows in data.values())
    assert data["artists"][0]["artist_name"] == "Radiohead"
    assert data["albums"][0]["album_name"] == "The Record"
    assert data["tracks"][0]["track_name"] == "Track 1"
    assert data["tracks"][-1]["track_name"] == "Track 20"


@pytest.mark.parametrize("days", [7, 30, 90, 182, 365, None])
def test_highlights_drilldowns_match_rankings(conn, cur, alice, days):
    conn.execute(
        """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
           VALUES (%s, 'RADIOHEAD', 'CREEP', 'pablo honey', now() - interval '1 day'),
                  (%s, 'Other artist', 'Creep', 'Pablo Honey', now() - interval '1 day'),
                  (%s, 'Radiohead', 'Creep', 'Pablo Honey', now() - interval '40 days'),
                  (%s, 'Radiohead', 'Creep', 'Pablo Honey', now() - interval '400 days')""",
        (alice, alice, alice, alice),
    )
    for kind, rankings in q.get_highlights(cur, alice, days).items():
        for item in rankings:
            filters = {"artist": item["artist_name"], "days": days}
            if kind == "tracks":
                filters["track"] = item["track_name"]
            elif kind == "albums":
                filters["album"] = item["album_name"]
            rows = q.get_scrobbles(cur, alice, None, 200, 0, **filters)
            assert len(rows) == item["plays"]
            assert q.count_scrobbles(cur, alice, None, **filters) == item["plays"]


def test_exact_drilldown_treats_punctuation_literally_and_preserves_paging(conn, cur, alice):
    artist, track, album = 'Artist "100%_"', 'Track "100%_"', 'Album "100%_"'
    values = [
        (artist, track, album),
        (artist.upper(), track.upper(), album.upper()),
        (artist + " extra", track, album),
        (artist, track + " extra", album + " extra"),
        ('Artist "100XX"', 'Track "100XX"', 'Album "100XX"'),
    ]
    for i, names in enumerate(values):
        conn.execute(
            """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
               VALUES (%s, %s, %s, %s, now() - make_interval(secs => %s))""",
            (alice, *names, i),
        )
    filters = dict(artist=artist, track=track, album=album, days=30)
    first = q.get_scrobbles(cur, alice, None, 1, 0, sort="track_name", **filters)
    second = q.get_scrobbles(cur, alice, None, 1, 1, sort="track_name", **filters)
    assert len(first) == len(second) == 1
    assert first[0]["listened_at"] != second[0]["listened_at"]
    assert q.count_scrobbles(cur, alice, None, **filters) == 2
    assert q.count_scrobbles(cur, alice, None, artist=artist) == 3


# --- streaks -----------------------------------------------------------------


def test_streaks_finds_consecutive_runs(cur, alice):
    # utc play days are 0,1,2 then a gap at 3, then 5,6. so a 3 day run and a
    # 2 day run, longest first.
    rows = q.get_streaks(cur, alice, "UTC")
    assert [r["length_days"] for r in rows] == [3, 2]
    assert rows[0]["start_day"] == at(0, 0).date()
    assert rows[0]["end_day"] == at(2, 0).date()


def test_streaks_ignore_the_server_timezone(conn, cur, alice):
    """the regression guard for the bug these tests originally caught.

    every date bucket used to be a bare `listened_at::date` or date_trunc, both
    of which resolve in the session timezone, so the answer depended on where the
    server ran: a 9pm monday play plus a 9am wednesday play reported a 2-day
    streak that never happened. they go through _LOCAL_DATE now, so the explicit
    tz argument is the only thing that decides.
    """
    conn.execute("SET TIME ZONE 'Pacific/Kiritimati'")  # UTC+14
    try:
        shifted_server = [r["length_days"] for r in q.get_streaks(cur, alice, "UTC")]
    finally:
        conn.execute("SET TIME ZONE 'UTC'")
    assert shifted_server == [3, 2]


def test_streaks_follow_the_requested_timezone(cur, alice):
    # day 5's play is 03:30 utc, so in new york it belongs to day 4. that turns
    # the utc [5,6] pair into [4] and [6], two separate single days.
    assert [r["length_days"] for r in q.get_streaks(cur, alice, "UTC")] == [3, 2]
    # ny days are -1,0,1,2,4,6, since three plays cross backwards over midnight,
    # so the runs become a 4 day one plus two isolated days.
    ny = q.get_streaks(cur, alice, "America/New_York")
    assert [r["length_days"] for r in ny] == [4, 1, 1]


# --- casing (the bug that made lowercase re-scrobbles look like discoveries) --


def test_discovery_folds_artist_casing(cur, alice):
    # three artists: Radiohead (both casings are one artist), boygenius, Nobody.
    rows = q.get_discovery(cur, alice, "UTC")
    assert sum(r["new_artists"] for r in rows) == 3


def test_loyalty_folds_casing_and_shows_the_common_spelling(cur, alice):
    rows = {r["artist_name"]: r for r in q.get_loyalty(cur, alice, "UTC")}
    assert "radiohead" not in rows  # not a separate row
    assert rows["Radiohead"]["plays"] == 6  # 5 + the lowercase one
    assert rows["Radiohead"]["active_days"] == 5


def test_loyalty_excludes_artists_under_five_plays(cur, alice):
    # HAVING COUNT(*) >= 5, and "Nobody" has one play
    assert "Nobody" not in {r["artist_name"] for r in q.get_loyalty(cur, alice, "UTC")}


def test_loyalty_excludes_one_day_binges_including_latest_day_burst(conn, cur, alice):
    """Heavy rotation requires >=5 plays across >=2 distinct local days, so a
    one-day binge never qualifies, even on the user's latest play day where
    1 / 1 used to score 1.00 and outrank steady favourites.
    """
    conn.execute(
        """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
           SELECT %s, 'Latest Burst', 'Track ' || n, NULL, %s + make_interval(hours => n)
           FROM generate_series(1, 5) AS n""",
        (alice, at(6, 10)),
    )
    rows = q.get_loyalty(cur, alice, "UTC")
    assert [r["artist_name"] for r in rows] == ["Radiohead"]
    assert float(rows[0]["loyalty"]) == pytest.approx(0.71)


def test_loyalty_counts_distinct_local_days_within_range(conn, cur, alice):
    # 4 plays at 23:00-23:03 UTC day 5 + 1 play at 01:00 UTC day 6:
    # 2 local days in UTC (included), 1 local day in New York (excluded).
    conn.execute(
        """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
           SELECT %s, 'Midnight Split', 'Track ' || n, NULL, %s + make_interval(mins => n)
           FROM generate_series(0, 3) AS n""",
        (alice, at(5, 23)),
    )
    conn.execute(
        """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
           VALUES (%s, 'Midnight Split', 'Track 4', NULL, %s)""",
        (alice, at(6, 1)),
    )
    # 1 play 20 days ago + 5 plays on day 6: qualifies all-time (2 days),
    # excluded in the 7-day range where only 1 day remains.
    conn.execute(
        """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
           VALUES (%s, 'Old Plus Burst', 'Early', NULL, %s)""",
        (alice, at(-10, 12)),
    )
    conn.execute(
        """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
           SELECT %s, 'Old Plus Burst', 'Burst ' || n, NULL, %s + make_interval(hours => n)
           FROM generate_series(1, 5) AS n""",
        (alice, at(6, 10)),
    )
    utc_all = {r["artist_name"] for r in q.get_loyalty(cur, alice, "UTC")}
    ny_all = {r["artist_name"] for r in q.get_loyalty(cur, alice, "America/New_York")}
    utc_week = {r["artist_name"] for r in q.get_loyalty(cur, alice, "UTC", days=7)}
    assert "Midnight Split" in utc_all
    assert "Midnight Split" not in ny_all
    assert "Old Plus Burst" in utc_all
    assert "Old Plus Burst" not in utc_week


def test_loyalty_window_is_measured_to_the_users_last_play(conn, cur, alice):
    # days_since_first_play runs to the user's last play, not the artist's own
    # span. Short Run has 5 plays across days 1 and 2 (own span 2 days -> 1.00),
    # while alice's last play is day 6 (denominator 6 -> 2/6 = 0.33).
    conn.execute(
        """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
           SELECT %s, 'Short Run', 'Track ' || n, NULL, %s + make_interval(hours => n)
           FROM generate_series(1, 4) AS n""",
        (alice, at(1, 10)),
    )
    conn.execute(
        """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
           VALUES (%s, 'Short Run', 'Track 5', NULL, %s)""",
        (alice, at(2, 10)),
    )
    rows = q.get_loyalty(cur, alice, "UTC")
    by_name = {r["artist_name"]: r for r in rows}
    assert by_name["Radiohead"]["days_since_first_play"] == 7  # day 0 through day 6
    assert by_name["Short Run"]["days_since_first_play"] == 6  # day 1 through day 6
    assert by_name["Short Run"]["active_days"] == 2
    assert float(by_name["Radiohead"]["loyalty"]) == pytest.approx(0.71)
    assert float(by_name["Short Run"]["loyalty"]) == pytest.approx(0.33)
    assert [r["artist_name"] for r in rows] == ["Radiohead", "Short Run"]


def test_loyalty_ranks_by_unrounded_share_while_returning_two_decimals(conn, cur):
    from decimal import Decimal

    with conn.cursor() as c:
        bob = qsync.create_user(c, "bob")
    # Latest user play is day 6.
    # Steady: 5 plays across days -10..-6 -> 5/17 = 0.2941... (rounds to 0.29)
    # Burstier: 6 plays (5 on day 0, 1 on day 6) -> 2/7 = 0.2857... (rounds to 0.29)
    # Burstier has more plays, so sorting on rounded loyalty breaks the tie the wrong way.
    for day in range(-10, -5):
        conn.execute(
            """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
               VALUES (%s, 'Steady', %s, NULL, %s)""",
            (bob, f"T{day}", at(day, 12)),
        )
    conn.execute(
        """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
           SELECT %s, 'Burstier', 'B' || n, NULL, %s + make_interval(hours => n)
           FROM generate_series(1, 5) AS n""",
        (bob, at(0, 1)),
    )
    conn.execute(
        """INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
           VALUES (%s, 'Burstier', 'B6', NULL, %s)""",
        (bob, at(6, 12)),
    )
    rows = q.get_loyalty(cur, bob, "UTC")
    assert [r["artist_name"] for r in rows] == ["Steady", "Burstier"]
    assert [r["loyalty"] for r in rows] == [Decimal("0.29"), Decimal("0.29")]
    assert [str(r["loyalty"]) for r in rows] == ["0.29", "0.29"]


# --- month boundaries --------------------------------------------------------


def _one_play_at_a_month_boundary(conn) -> int:
    """one play at 2025-08-01 01:00 utc, which is 2025-07-31 21:00 in new york.
    tagged, so the genre-aware queries have something to join against."""
    with conn.cursor() as c:
        user_id = qsync.create_user(c, "bob")
        qsync.insert_scrobble(
            c,
            user_id,
            {
                "artist": "A",
                "name": "T",
                "album": None,
                "uts": int(datetime(2025, 8, 1, 1, 0, tzinfo=timezone.utc).timestamp()),
            },
        )
        qsync.insert_artist_tag(c, "A", "rock", 100)
    conn.commit()
    return user_id


@pytest.mark.parametrize(
    "call,key",
    [
        (lambda cur, uid, tz: q.get_listening_time(cur, uid, "month", tz), "month"),
        (lambda cur, uid, tz: q.get_monthly_summary(cur, uid, tz), "month"),
        (lambda cur, uid, tz: q.get_discovery(cur, uid, tz), "month"),
        (lambda cur, uid, tz: q.get_tag_shift(cur, uid, "month", tz), "period_start"),
    ],
)
def test_month_buckets_follow_the_requested_timezone(conn, cur, call, key):
    """date_trunc on a timestamptz also resolves in the session timezone, so a
    9pm july 31st play in new york used to count in august. every monthly bucket
    goes through _LOCAL_MONTH or _LOCAL_PERIOD now."""
    user_id = _one_play_at_a_month_boundary(conn)
    assert call(cur, user_id, "UTC")[0][key] == date(2025, 8, 1)
    assert call(cur, user_id, "America/New_York")[0][key] == date(2025, 7, 1)


# --- the clock invariant -----------------------------------------------------
# every heatmap cell is clickable and drills into a date:/part: search. if the
# clock's bucketing and the search filter's bucketing ever drift, a cell shows
# one number and returns a different set of rows. they share _LOCAL_DATE and
# _PART_OF_DAY to stop that, and these tests keep it true.


@pytest.mark.parametrize("tz", ["UTC", "America/New_York", "Asia/Tokyo"])
def test_every_clock_cell_equals_the_rows_its_filter_returns(cur, alice, tz):
    cells = q.get_listening_clock(cur, alice, tz)
    assert cells, "fixture data fell outside the clock's time window"
    assert sum(c["plays"] for c in cells) == CORPUS_PLAYS
    for cell in cells:
        search = f'date:{cell["start"].isoformat()} part:{q.PART_NAMES[cell["part"]]}'
        assert q.count_scrobbles(cur, alice, search, tz=tz) == cell["plays"], search


def test_clock_buckets_by_local_day_not_utc_day(cur, alice):
    # 14:00 utc on day 2 is the afternoon in utc, and still the morning in new york
    day = at(2, 0).date()
    utc = {(c["start"], c["part"]): c["plays"] for c in q.get_listening_clock(cur, alice, "UTC")}
    ny = {(c["start"], c["part"]): c["plays"] for c in q.get_listening_clock(cur, alice, "America/New_York")}
    assert (utc[(day, 1)], utc.get((day, 0))) == (1, None)
    assert (ny[(day, 0)], ny.get((day, 1))) == (1, None)


# --- paged table: the total can never disagree with the rows ------------------


@pytest.mark.parametrize(
    "search",
    [
        None,
        "artist:radiohead",
        "boygenius",
        'album:"In Rainbows"',
        "year:1999",
        "date:2026-02-31",  # impossible date, falls through to free text
        "month:13",  # out of range, same
        "foo:bar",  # unknown field, same
        "no such thing",
    ],
)
def test_scrobble_total_always_matches_the_page(cur, alice, search):
    # limit above the corpus size, so total and len(rows) must be equal for the
    # shared where clause to be doing its job.
    rows = q.get_scrobbles(cur, alice, search, limit=200, offset=0)
    assert q.count_scrobbles(cur, alice, search) == len(rows)


def test_artist_search_is_case_insensitive(cur, alice):
    # ilike, and both casings belong to the same artist
    assert q.count_scrobbles(cur, alice, "artist:RADIOHEAD") == 6


def test_offset_pages_without_repeating_rows(cur, alice):
    first = q.get_scrobbles(cur, alice, None, limit=5, offset=0)
    second = q.get_scrobbles(cur, alice, None, limit=5, offset=5)
    assert len(first) == len(second) == 5
    assert not {r["track_name"] for r in first} & {r["track_name"] for r in second}


def test_unknown_sort_column_falls_back_instead_of_raising(cur, alice):
    # sort is whitelisted, so a junk value must not reach the order by
    rows = q.get_scrobbles(cur, alice, None, limit=5, offset=0, sort="; DROP TABLE users")
    assert len(rows) == 5


# --- regression guards for the three bugs found in the 2026-07-30 sweep -------
# all three were invisible from the ui with one account, which is exactly the
# kind of thing tests are for.


def test_comparing_a_user_with_themselves_scores_100(conn, cur, alice):
    """was 0% next to a full list of shared artists, because the row-splitting
    loop put everything on one side and cosine against {} is 0. typing your own
    handle into the compare box is the first thing anyone tries."""
    # compatibility is a genre-vector comparison, so it needs tagged artists
    with conn.cursor() as c:
        qsync.insert_artist_tag(c, "Radiohead", "alternative rock", 100)
        qsync.insert_artist_tag(c, "boygenius", "indie rock", 100)
    conn.commit()
    with_self = q.get_compatibility(cur, alice, alice)
    assert with_self["score"] == 100.0
    assert with_self["shared_artist_count"] > 0


def test_compatibility_answers_the_same_every_time(conn, cur, alice):
    """genres with equal shares came out in set order, which python shuffles per
    process, so the cut at 10 or 15 showed different genres after a restart."""
    with conn.cursor() as c:
        bob = qsync.create_user(c, "bob")
        for n, name in enumerate("dcba"):
            qsync.insert_artist_tag(c, name, f"genre {name}", 100)
            for user in (alice, bob):
                qsync.insert_scrobble(c, user, {
                    "artist": name, "name": "x", "album": None, "uts": int(at(3, 1, n).timestamp())})
    conn.commit()
    result = q.get_compatibility(cur, alice, bob)
    genres = [f"genre {name}" for name in "abcd"]
    assert [t["tag"] for t in result["shared_tags"]] == genres
    assert [t["tag"] for t in result["divergent_tags"]] == genres
    assert [a["artist_name"] for a in result["shared_artists"]] == list("abcd")


# the recommender path runs on a plain tuple cursor in production, since
# _refresh_recommendations uses conn.cursor(), so these use one too rather than
# the dict_row cursor the analytics layer needs.


def test_recommendations_exclude_played_artists_across_casing(conn, alice):
    """the exclusion set came from scrobbles and the candidate list from
    artist_tags, each keyed on its own raw spelling. a user with 22 plays of
    "Charli xcx" was recommended "Charli XCX"."""
    from app import recommender
    from app.queries import recommend as qrec

    with conn.cursor() as c:
        # alice plays Radiohead/radiohead, boygenius and Nobody. tag Radiohead
        # under a third casing so the corpus and the play list disagree.
        # two tags over four artists so idf is non-zero: with a single shared tag
        # every vector is empty, nothing is recommended, and this test would pass
        # no matter what the exclusion does.
        qsync.insert_artist_tag(c, "RADIOHEAD", "shoegaze", 100)
        qsync.insert_artist_tag(c, "boygenius", "shoegaze", 100)
        qsync.insert_artist_tag(c, "Nobody", "jazz", 100)
        qsync.insert_artist_tag(c, "Some Stranger", "jazz", 100)
        conn.commit()

        corpus: dict[str, dict[str, float]] = {}
        for artist, tag, weight in qrec.get_tag_corpus(c):
            corpus.setdefault(artist, {})[tag] = float(weight)
        play_rows = qrec.get_user_play_counts(c, alice)
        plays = {artist: total for artist, total, _ in play_rows}
        recent = {artist: rec for artist, _, rec in play_rows if rec > 0}

    vectors = recommender.build_artist_vectors(corpus, recommender.compute_idf(corpus))
    ranked = recommender.recommend(
        recommender.build_user_vector(plays, vectors),
        vectors,
        set(plays),
        recent_vector=recommender.build_user_vector(recent, vectors),
    )
    assert ranked, "nothing scored; the assertion below would be vacuous"
    assert "radiohead" not in {a.lower() for a, _ in ranked}


def test_tag_corpus_gives_one_vector_per_artist(conn, alice):
    """two casings meant two vectors, so the same act could win two slots and
    appear twice in one list."""
    from app.queries import recommend as qrec

    with conn.cursor() as c:
        qsync.insert_artist_tag(c, "Radiohead", "alternative rock", 100)
        qsync.insert_artist_tag(c, "radiohead", "alternative rock", 90)
        conn.commit()
        artists = [artist for artist, _, _ in qrec.get_tag_corpus(c)]
    assert artists, "corpus came back empty; the test would pass vacuously"
    assert len(artists) == len({a.lower() for a in artists})


# --- candidate pool widening --------------------------------------------------
# every artist in the corpus otherwise arrives through scrobbles, so candidates
# ("tagged artists you have not played") are empty by construction at one user.
# these cover the two db-side halves. the Last.fm call itself is not tested.


def test_filter_unknown_artists_drops_played_and_tagged(conn, alice):
    """the bound on api cost. anything already scrobbled, or already asked
    about, must not come back, or every pass re-fetches the same artists."""
    from app.queries import recommend as qrec

    with conn.cursor() as c:
        qsync.insert_artist_tag(c, "Already Tagged", "rock", 100)
        conn.commit()
        got = qrec.filter_unknown_artists(
            c, ["RADIOHEAD", "Already Tagged", "Genuinely New"]
        )
    assert got == ["Genuinely New"]  # played (any casing) and tagged both dropped


def test_filter_unknown_artists_handles_an_empty_batch(conn, alice):
    from app.queries import recommend as qrec

    with conn.cursor() as c:
        assert qrec.filter_unknown_artists(c, []) == []


def test_a_tagged_unplayed_artist_becomes_recommendable(conn, alice):
    """the whole point: an artist with tags but no scrobbles is a candidate,
    which is what the widening step creates."""
    from app import recommender
    from app.queries import recommend as qrec

    with conn.cursor() as c:
        qsync.insert_artist_tag(c, "Radiohead", "shoegaze", 100)
        qsync.insert_artist_tag(c, "boygenius", "shoegaze", 100)
        qsync.insert_artist_tag(c, "Nobody", "jazz", 100)
        qsync.insert_artist_tag(c, "Widened Candidate", "shoegaze", 100)  # no scrobbles
        conn.commit()

        corpus: dict[str, dict[str, float]] = {}
        for artist, tag, weight in qrec.get_tag_corpus(c):
            corpus.setdefault(artist, {})[tag] = float(weight)
        play_rows = qrec.get_user_play_counts(c, alice)
        plays = {artist: total for artist, total, _ in play_rows}
        recent = {artist: rec for artist, _, rec in play_rows if rec > 0}

    vectors = recommender.build_artist_vectors(corpus, recommender.compute_idf(corpus))
    ranked = recommender.recommend(
        recommender.build_user_vector(plays, vectors),
        vectors,
        set(plays),
        recent_vector=recommender.build_user_vector(recent, vectors),
    )
    assert "Widened Candidate" in {artist for artist, _ in ranked}


# --- the tag exclusion rule ---------------------------------------------------


def test_tag_view_reads_only_the_artists_asked_for(conn, cur, alice):
    """every genre query asks the view about one listener's artists. if the view
    ever materializes a step, the filter stops reaching the table and each query
    pays for every artist's tags again, which was 350ms on a 15k-artist corpus.
    """
    with conn.cursor() as c:
        c.execute("SET LOCAL enable_seqscan = off")  # a tiny table would seq scan
        c.execute("EXPLAIN SELECT * FROM artist_tags_clean WHERE artist_name = ANY(%s)", (["Radiohead"],))
        plan = "\n".join(row[0] for row in c.fetchall())
    assert "CTE Scan" not in plan, plan
    assert "Index Cond: (artist_name = ANY" in plan, plan


def test_context_tags_suppress_pop_and_hiphop(conn, cur, alice):
    """"pop" on a bollywood playback singer is crowd shorthand for "popular",
    not the western genre, and it swamped the real tag. the blocklist cannot
    express this because these tags are only wrong in combination."""
    with conn.cursor() as c:
        qsync.insert_artist_tag(c, "Arijit Singh", "bollywood", 100)
        qsync.insert_artist_tag(c, "Arijit Singh", "pop", 90)
        qsync.insert_artist_tag(c, "Arijit Singh", "hip hop", 80)  # aliases to hip-hop
        qsync.insert_artist_tag(c, "Arijit Singh", "hindi", 70)
        # A control: no context tag, so pop survives untouched.
        qsync.insert_artist_tag(c, "Carly Rae Jepsen", "pop", 100)
    conn.commit()

    cur.execute(
        "SELECT tag FROM artist_tags_clean WHERE artist_name = 'Arijit Singh'"
    )
    tags = {r["tag"] for r in cur.fetchall()}
    assert tags == {"bollywood", "hindi"}, tags
    cur.execute("SELECT tag FROM artist_tags_clean WHERE artist_name = 'Carly Rae Jepsen'")
    assert {r["tag"] for r in cur.fetchall()} == {"pop"}


# --- the range picker ---------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        lambda cur, uid, days: q.get_tag_shift(cur, uid, "month", "UTC", days),
        lambda cur, uid, days: q.get_binges(cur, uid, 1, days),
        lambda cur, uid, days: q.get_song_binges(cur, uid, 1, days),
        lambda cur, uid, days: q.get_loyalty(cur, uid, "UTC", days),
        lambda cur, uid, days: q.get_artists(cur, uid, days),
        lambda cur, uid, days: q.get_listening_clock(cur, uid, "UTC", days),
        lambda cur, uid, days: q.get_listening_time(cur, uid, "day", "UTC", days),
    ],
)
def test_range_picker_narrows_and_never_widens(conn, cur, alice, call):
    """a wider window can never return fewer rows than a narrower one. a cheap
    invariant that catches a params list spliced in the wrong order, which is the
    realistic way these break."""
    with conn.cursor() as c:
        qsync.insert_artist_tag(c, "Radiohead", "alternative rock", 100)
        qsync.insert_artist_tag(c, "boygenius", "indie rock", 100)
    conn.commit()
    # fixture plays span days 0-6 starting 10 days ago, so a 3 day window is
    # empty, 30 days holds all of them, and all-time must match 30 days.
    counts = [len(call(cur, alice, d)) for d in (3, 30, None)]
    assert counts[0] == 0
    assert counts[1] == counts[2] > 0


# --- idempotency -------------------------------------------------------------
# the sync high-water mark is the moment a sync started, so every sync re-offers
# rows it already inserted. ON CONFLICT DO NOTHING is the only thing making that
# safe, and nothing verified it. testing the query layer rather than
# sync_service.join is deliberate: the guarantee lives in the sql, and a test
# that reached Last.fm would be slow and rate-limited.


def _count(conn, table: str) -> int:
    with conn.cursor() as c:
        c.execute(f"SELECT count(*) FROM {table}")
        return c.fetchone()[0]


def test_usernames_are_normalized_before_storage_and_lookup(conn):
    with conn.cursor() as cur:
        user_id = qsync.create_user(cur, " I-Sleep ")
        cur.execute("SELECT lastfm_username FROM users WHERE id = %s", (user_id,))
        assert cur.fetchone()[0] == "i-sleep"
        assert qsync.get_user(cur, " I-SLEEP ")[0] == user_id
        assert qsync.create_user(cur, "i-sleep") == user_id
    with conn.cursor(row_factory=dict_row) as cur:
        assert q.get_user(cur, "I-sleep")["id"] == user_id
    assert _count(conn, "users") == 1


def test_reinserting_the_same_scrobble_changes_nothing(conn, alice):
    replay = {
        "artist": "Radiohead",
        "name": "Creep",
        "album": "Pablo Honey",
        "uts": int(at(0, 2).timestamp()),
    }
    with conn.cursor() as c:
        for _ in range(3):
            qsync.insert_scrobble(c, alice, replay)
    assert _count(conn, "scrobbles") == CORPUS_PLAYS


def test_a_genuine_replay_at_a_new_time_does_insert(conn, alice):
    # positive control: proves the test above catches the conflict clause and
    # not just a broken insert.
    with conn.cursor() as c:
        qsync.insert_scrobble(
            c,
            alice,
            {
                "artist": "Radiohead",
                "name": "Creep",
                "album": "Pablo Honey",
                "uts": int(at(7, 9).timestamp()),
            },
        )
    assert _count(conn, "scrobbles") == CORPUS_PLAYS + 1


def test_reinserting_enrichment_rows_changes_nothing(conn, alice):
    with conn.cursor() as c:
        for _ in range(2):
            qsync.insert_track_duration(c, "Radiohead", "Creep", 238000)
            qsync.insert_artist_tag(c, "Radiohead", "alternative rock", 100)
    assert _count(conn, "track_durations") == 1
    assert _count(conn, "artist_tags") == 1

    # a second pass must not overwrite either, so the first value stands
    with conn.cursor() as c:
        qsync.insert_track_duration(c, "Radiohead", "Creep", 999)
        c.execute("SELECT duration_ms FROM track_durations")
        assert c.fetchone()[0] == 238000


def test_backfill_work_lists_empty_out_as_they_are_filled(conn, alice):
    """the incremental guarantee: a NOT EXISTS work list must shrink as rows
    land, or the pass re-fetches the same tracks forever."""
    with conn.cursor() as c:
        missing = qsync.get_tracks_missing_durations(c, alice)
        assert len(missing) == CORPUS_PLAYS  # every track is unknown at first
        for artist, track in missing:
            qsync.insert_track_duration(c, artist, track, 200000)
        assert qsync.get_tracks_missing_durations(c, alice) == []

        artists = qsync.get_artists_missing_tags(c, alice)
        assert {a for (a,) in artists} == {"Radiohead", "radiohead", "boygenius", "Nobody"}
        for (artist,) in artists:
            qsync.insert_artist_tag(c, artist, "rock", 100)
        assert qsync.get_artists_missing_tags(c, alice) == []
