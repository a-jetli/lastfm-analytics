"""the made-up listener. a day's plays must never change, because every sync
re-reads two weeks and a drifted play would be stored a second time."""

from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
from psycopg.rows import dict_row

from app import demo
from app.queries import habits
from app.queries import sync as qsync

# summer time, a leap day and a far year
NOWS = [datetime(2026, 7, 15, 18, tzinfo=timezone.utc),
        datetime(2028, 2, 29, 20, tzinfo=timezone.utc),
        datetime(2030, 10, 20, 4, 30, tzinfo=timezone.utc)]
LENGTHS = {(a["artist"], title): ms / 1000 for a in demo.SONGS for title, _, ms in a["songs"]}


def _plays(now, since=None):
    return demo.recent_tracks(limit=10**6, since=since, now=now)[0]


def _times(plays):
    return [int(p["uts"]) for p in plays]


@pytest.mark.parametrize("now", NOWS)
@pytest.mark.parametrize("later", [timedelta(minutes=20), timedelta(hours=9), timedelta(days=9)])
def test_a_later_sync_only_adds_plays(now, later):
    since = int((now - timedelta(days=14)).timestamp())
    before, after = _plays(now, since), _plays(now + later, since)

    assert before == [p for p in _plays(now) if int(p["uts"]) >= since]
    assert before == [p for p in after if int(p["uts"]) <= now.timestamp()]
    assert max(_times(after)) <= (now + later).timestamp()


def test_pages_join_into_the_whole_history():
    since = int((NOWS[0] - timedelta(days=30)).timestamp())
    whole = _plays(NOWS[0], since)
    pages = demo.recent_tracks(limit=200, since=since, now=NOWS[0])[1]
    joined = [p for n in range(pages) for p in demo.recent_tracks(n + 1, 200, since, NOWS[0])[0]]

    assert joined == whole
    assert demo.recent_tracks(since=int(whole[0]["uts"]) + 1, now=NOWS[0]) == ([], 1)


@pytest.mark.parametrize("now", NOWS)
def test_two_years_look_like_a_person(now):
    plays = _plays(now)[::-1]
    times, artists = _times(plays), Counter(p["artist"] for p in plays).most_common()

    assert 18_000 <= len(plays) <= 28_000
    assert len(artists) >= 170
    assert artists[0][1] < .09 * len(plays)
    # nobody hears two songs at once
    assert all(b - a >= LENGTHS[p["artist"], p["name"]] for a, b, p in zip(times, times[1:], plays))


def test_every_habit_shows_up(conn):
    with conn.cursor(row_factory=dict_row) as cur:
        with conn.cursor() as plain:
            user_id = qsync.create_user(plain, "demo")
        with cur.copy("COPY scrobbles (user_id, artist_name, track_name, album_name, listened_at)"
                      " FROM STDIN") as copy:
            for p in _plays(NOWS[0]):
                played = datetime.fromtimestamp(int(p["uts"]), timezone.utc)
                copy.write_row((user_id, p["artist"], p["name"], p["album"], played))
        found = habits.get_habits(cur, user_id, "America/New_York")

    assert {name: len(rows) >= 3 for name, rows in found.items()} == dict.fromkeys(habits.HABITS, True)
