"""ranges, chart movement, the artist page and habits."""

from datetime import date, datetime, timedelta, timezone

import pytest
from psycopg.rows import dict_row

from app.queries import analytics as q
from app.queries import habits as h
from app.queries import sync as qsync
from tests.test_api import client  # noqa: F401


@pytest.fixture
def cur(conn):
    with conn.cursor(row_factory=dict_row) as c:
        yield c


NOW = datetime.now(timezone.utc)


def ago(days: float, minutes: int = 0) -> datetime:
    return NOW - timedelta(days=days) + timedelta(minutes=minutes)


def on(day: str, hour: int = 12, minute: int = 0) -> datetime:
    return datetime.fromisoformat(day).replace(hour=hour, minute=minute, tzinfo=timezone.utc)


@pytest.fixture
def seed(conn):
    def _seed(plays, username="charts"):
        with conn.cursor() as c:
            uid = qsync.create_user(c, username)
            for artist, track, when in plays:
                qsync.insert_scrobble(c, uid, {
                    "artist": artist, "name": track, "album": f"{artist} LP",
                    "uts": int(when.timestamp())})
        conn.commit()
        return uid
    return _seed


def burst(artist, day, plays, track="Song", hour=12):
    """`plays` plays on one day, four minutes apart."""
    return [(artist, track, on(day, hour) + timedelta(minutes=4 * n)) for n in range(plays)]


# --- movement ------------------------------------------------------------------


def test_highlights_say_where_each_row_stood_before(cur, seed):
    uid = seed(
        [("Climber", "A", ago(5, n)) for n in range(3)] + [("climber", "A", ago(40))]
        + [("Faller", "B", ago(6, n)) for n in range(2)] + [("Faller", "B", ago(41, n)) for n in range(4)]
        + [("Fresh", "C", ago(7))]
    )
    for kind in ("artists", "tracks", "albums"):
        rows = q.get_highlights(cur, uid, 30)[kind]
        assert [(r["artist_name"], r["previous_rank"]) for r in rows] == [
            ("Climber", 2), ("Faller", 1), ("Fresh", None)], kind
    assert all(r["previous_rank"] is None for r in q.get_highlights(cur, uid)["artists"])


def test_totals_know_when_there_is_something_to_compare(cur, seed):
    uid = seed([("A", "x", ago(5)), ("a", "y", ago(6)), ("B", "z", ago(40))])
    month = q.get_totals(cur, uid, 30)
    assert (month["plays"], month["artists"], month["compared"]) == (2, 1, True)
    everything = q.get_totals(cur, uid)
    assert (everything["plays"], everything["artists"], everything["compared"]) == (3, 2, False)
    assert everything["first_day"] == ago(40).date()
    assert q.get_totals(cur, uid, 90)["compared"] is False


def test_new_artists_kept_counts_a_later_day_inside_thirty(cur, seed, conn):
    uid = seed([
        ("Old", "x", on("2026-01-01")), ("Old", "x", on("2026-01-02")),
        ("LastOldDay", "x", on("2026-01-30")), ("LastOldDay", "x", on("2026-02-01", 15)),
        ("SameDay", "x", on("2026-01-31", 9)), ("SameDay", "y", on("2026-01-31", 20)),
        ("Day30", "x", on("2026-02-01")), ("day30", "y", on("2026-03-03", 13)),
        ("Day31", "x", on("2026-02-01", 13)), ("Day31", "y", on("2026-03-04")),
        ("Often", "x", on("2026-02-01", 14)), ("Often", "y", on("2026-02-05")), ("Often", "y", on("2026-02-09")),
        ("TooRecent", "x", on("2026-03-02")), ("TooRecent", "x", on("2026-03-03")),
    ])

    def kept():
        t = q.get_totals(cur, uid)
        return t["tried"], t["kept"]

    assert kept() == (4, 2)
    with conn.cursor() as c:
        qsync.update_last_synced(c, uid, on("2026-04-01", 23))
    conn.commit()
    assert kept() == (4, 2)
    with conn.cursor() as c:
        qsync.update_last_synced(c, uid, on("2026-04-02", 1))
    conn.commit()
    assert kept() == (5, 3)
    assert "kept" not in q.get_totals(cur, uid, 30)


def test_new_artists_kept_uses_the_listeners_days(cur, seed):
    uid = seed([("Old", "x", on("2026-01-01")), ("Late", "x", on("2026-03-01", 1)),
                ("Late", "y", on("2026-03-01", 9)), ("Old", "x", on("2026-05-01"))])
    assert [q.get_totals(cur, uid, tz=tz)["kept"] for tz in ("UTC", "America/New_York")] == [0, 1]


def test_burst_week_starts_on_its_first_play(cur, seed):
    uid = seed([("A", "x", on("2026-03-01"))] + [("A", "x", on(f"2026-05-0{d}")) for d in (2, 3, 4)])
    row = q.get_song_binges(cur, uid, 3)[0]
    assert (row["peak_plays"], row["week_start"]) == (3, date(2026, 5, 2))
    assert q.get_binges(cur, uid, 3)[0]["week_start"] == date(2026, 5, 2)


@pytest.mark.parametrize("period", ["day", "week", "month"])
def test_every_heatmap_cell_opens_the_plays_it_counts(cur, seed, period):
    uid = seed([("A", f"t{n}", ago(n * 3.3)) for n in range(40)])
    tz = "Asia/Kolkata"
    cells = q.get_listening_clock(cur, uid, tz, None, period)
    assert sum(c["plays"] for c in cells) == 40
    for c in cells:
        s = c["start"]
        end = {"day": s + timedelta(days=1), "week": s + timedelta(days=7),
               "month": (s + timedelta(days=32)).replace(day=1)}[period]
        search = f"part:{q.PART_NAMES[c['part']]}"
        assert q.count_scrobbles(cur, uid, search, f"{s}T05:00", f"{end}T05:00", tz) == c["plays"]


def test_parts_of_the_day_and_a_night_that_runs_past_midnight(cur, seed):
    # friday january 2, 2026, and the saturday after it
    uid = seed([("A", clock, on(day, int(clock[:2])) + timedelta(minutes=int(clock[3:]))) for day, clock in (
        ("2026-01-02", "04:59"), ("2026-01-02", "05:00"), ("2026-01-02", "11:59"), ("2026-01-02", "12:00"),
        ("2026-01-02", "19:59"), ("2026-01-02", "20:00"), ("2026-01-03", "02:00"), ("2026-01-03", "05:01"))])
    cells = {(str(c["start"]), q.PART_NAMES[c["part"]]): c["plays"] for c in q.get_listening_clock(cur, uid, "UTC", None)}
    assert cells == {("2026-01-01", "night"): 1, ("2026-01-02", "morning"): 2, ("2026-01-02", "afternoon"): 2,
                     ("2026-01-02", "night"): 2, ("2026-01-03", "morning"): 1}
    tracks = lambda search: {r["track_name"] for r in q.get_scrobbles(cur, uid, search, 50, 0)}
    assert tracks("day:friday part:night") == tracks("date:2026-01-02 part:night") == {"20:00", "02:00"}
    # without a part, a friday is a plain calendar day
    assert "02:00" not in tracks("day:friday") and "04:59" in tracks("day:friday")



# --- the artist page ------------------------------------------------------------


def test_artist_page_follows_the_range(cur, seed):
    uid = seed(
        [("Muse", "Old", ago(100, n)) for n in range(5)]
        + [("Muse", "New", ago(3, n)) for n in range(2)] + [("muse", "Other", ago(2))]
        + [("Rival", "R", ago(4, n)) for n in range(4)]
    )
    month = q.get_artist_detail(cur, uid, "MUSE", "UTC", 30, "day")
    assert (month["name"], month["plays"], month["rank"]) == ("Muse", 3, 2)
    assert (month["active_days"], month["longest_run"]) == (2, 2)
    assert [t["track_name"] for t in month["your_tracks"]] == ["New", "Other"]
    assert (month["biggest_day"]["plays"], month["biggest_day"]["track_name"]) == (2, "New")
    assert sum(b["plays"] for b in month["series"]) == 3

    everything = q.get_artist_detail(cur, uid, "Muse", "UTC", None, "month")
    assert (everything["plays"], everything["rank"]) == (8, 1)
    assert everything["biggest_day"]["track_plays"] == 5
    assert everything["first_play"]["track_name"] == month["first_play"]["track_name"] == "Old"
    assert all(1 <= c["rank"] <= 2 for c in everything["chart_run"])


def test_chart_run_only_lists_periods_in_the_top_ten(cur, seed):
    crowd = [(f"Act {n}", f"s{n}", on("2026-03-10", 12, m)) for n in range(10) for m in range(2)]
    uid = seed([("Me", "s", on("2026-02-10"))] + crowd + [("Me", "s", on("2026-03-11"))])
    run = q.get_artist_detail(cur, uid, "Me", "UTC", None, "month")["chart_run"]
    assert [(c["start"], c["rank"]) for c in run] == [(date(2026, 2, 1), 1)]


def test_months_running_stops_at_a_gap_and_skips_this_month(cur, seed):
    first = NOW.replace(day=1, hour=12, minute=0, second=0, microsecond=0)
    months = [first]
    for _ in range(6):
        months.append((months[-1] - timedelta(days=2)).replace(day=1))
    # played one, two, three and five months ago, but not four
    uid = seed([("Loyal", "s", months[n]) for n in (1, 2, 3, 5)])
    assert q.get_artist_detail(cur, uid, "Loyal")["months_running"] == 3


def test_unplayed_artist_page_is_empty_not_an_error(cur, seed):
    uid = seed([("A", "x", ago(1))])
    page = q.get_artist_detail(cur, uid, "Nobody", "UTC", 30, "day")
    assert (page["plays"], page["rank"], page["first_play"], page["biggest_day"]) == (0, None, None, None)
    assert page["series"] == page["chart_run"] == page["your_tracks"] == []


def test_junk_period_falls_back(client):
    for path in ("hours", "clock"):
        assert client.get(f"/analytics/alice/{path}", params={"period": "x\'; --"}).status_code == 200


# --- habits ----------------------------------------------------------------------


def test_comeback_needs_a_gap_and_a_return_that_lasts(cur, seed):
    before = burst("Muse", "2026-01-01", 3) + burst("Muse", "2026-01-03", 2)
    one_play_return = [("Blur", "x", w) for _, _, w in before] + burst("Blur", "2026-04-01", 1)
    uid = seed(before + burst("Muse", "2026-03-05", 2) + burst("muse", "2026-03-08", 1) + one_play_return)
    assert h.get_habits(cur, uid)["comebacks"] == [{
        "artist_name": "Muse", "first_day": "2026-01-01", "last_day": "2026-01-03",
        "return_day": "2026-03-05", "gap_days": 60, "plays_before": 5, "plays_after": 3}]


def test_gap_one_day_short_is_not_a_comeback(cur, seed):
    uid = seed(burst("Muse", "2026-01-01", 3) + burst("Muse", "2026-01-03", 2)
               + burst("Muse", "2026-03-04", 2) + burst("Muse", "2026-03-08", 1))
    assert "comebacks" not in h.get_habits(cur, uid)


def test_grower_clicks_after_six_quiet_months(cur, seed):
    uid = seed(burst("Cole", "2025-01-01", 2) + burst("Cole", "2025-08-01", 12) + burst("Cole", "2025-08-10", 8)
               + burst("Always", "2025-01-01", 20) + burst("Always", "2025-08-01", 20))
    assert h.get_habits(cur, uid)["growers"] == [{
        "artist_name": "Cole", "first_day": "2025-01-01", "click_day": "2025-08-01",
        "wait_days": 212, "total_plays": 22}]


def test_instant_favorite_skips_the_first_month_of_a_history(cur, seed):
    week = lambda name, month: sum((burst(name, f"2026-{month}-{d}", 7) for d in ("10", "11", "12")), [])
    uid = seed(burst("Start", "2026-01-01", 1) + week("TooEarly", "01") + week("Found", "03"))
    assert [(r["artist_name"], r["week_plays"]) for r in h.get_habits(cur, uid)["instant_favorites"]] == [("Found", 21)]


def test_one_song_artist_needs_nearly_every_play(cur, seed):
    days = ["2026-01-0%d" % n for n in range(1, 6)]
    uid = seed(sum((burst("Skillet", d, 4, "Monster") for d in days), []) + burst("Skillet", "2026-01-06", 1, "Hero")
               + sum((burst("Mixed", d, 4, "Hit", 18) for d in days), []) + burst("Mixed", "2026-01-06", 6, "Other", 18))
    assert h.get_habits(cur, uid)["one_song_artists"] == [
        {"artist_name": "Skillet", "track_name": "Monster", "track_plays": 20, "total_plays": 21}]


def test_session_ends_at_a_long_break(cur, seed):
    long = [("A", "x", on("2026-01-01", 10) + timedelta(minutes=20 * n)) for n in range(16)]
    broken = [("A", "x", on("2026-01-02", 10) + timedelta(minutes=21 * n)) for n in range(16)]
    sessions = h.get_habits(cur, seed(long + broken))["long_sessions"]
    assert [(s["plays"], float(s["hours"])) for s in sessions] == [(16, 5.0)]


def test_habits_follow_the_listeners_day_and_vanish_when_empty(client):
    assert client.get("/analytics/alice/habits").json() == {}
    assert client.get("/analytics/no-such-user/habits").status_code == 404
    assert client.get("/analytics/alice/habits", params={"tz": "Mars/Phobos"}).status_code == 200


def test_new_routes_over_http(client):
    totals = client.get("/analytics/ALICE/totals", params={"days": 30}).json()
    assert (totals["plays"], totals["artists"], totals["compared"]) == (12, 3, False)
    rows = client.get("/analytics/alice/artists", params={"days": 30}).json()
    assert rows[0] == {"artist_name": "Radiohead", "plays": 6}
    page = client.get("/analytics/alice/artist", params={"name": "radiohead", "days": 30, "period": "day"}).json()
    assert (page["plays"], page["rank"], page["chart_period"]) == (6, 1, "week")
