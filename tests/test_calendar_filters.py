from datetime import date, datetime, timedelta, timezone

import pytest
from psycopg.rows import dict_row

from app.queries import analytics as q, sync as qsync

NY = "America/New_York"
PLAYS = [
    ("ny_2024_end", (2025, 1, 1, 4, 59, 59)), ("ny_2025_start", (2025, 1, 1, 5, 0)),
    ("dst_spr_sun", (2025, 3, 10, 3, 30)), ("dst_spr_mon", (2025, 3, 10, 4, 0)),
    ("ny_jul_end", (2025, 8, 1, 1, 0)), ("ny_aug_start", (2025, 8, 1, 4, 0)),
    ("dst_fall_sun", (2025, 11, 3, 4, 30)), ("dst_fall_mon", (2025, 11, 3, 5, 0)),
    ("ny_2025_end", (2026, 1, 1, 1, 0)), ("ny_2026_start", (2026, 1, 1, 5, 0)),
]
NY_2025 = {name for name, _ in PLAYS[1:-1]}


@pytest.fixture
def cal_user(conn):
    with conn.cursor() as c:
        uid = qsync.create_user(c, "caluser")
        for name, ts in PLAYS:
            qsync.insert_scrobble(c, uid, {"artist": "A", "name": name, "album": None, "uts": int(datetime(*ts, tzinfo=timezone.utc).timestamp())})
    conn.commit()
    with conn.cursor(row_factory=dict_row) as cur:
        yield uid, cur


def _tracks(cur, uid: int, search=None, *, start=None, end=None, tz="UTC") -> set[str]:
    rows = q.get_scrobbles(cur, uid, search, 200, 0, start=start, end=end, tz=tz)
    assert q.count_scrobbles(cur, uid, search, start=start, end=end, tz=tz) == len(rows)
    return {r["track_name"] for r in rows}


@pytest.mark.parametrize("kw,expected", [
    ({"search": "month:july", "tz": NY}, {"ny_jul_end"}), ({"search": "month:august", "tz": NY}, {"ny_aug_start"}),
    ({"search": "month:july", "tz": "UTC"}, set()), ({"search": "month:august", "tz": "UTC"}, {"ny_jul_end", "ny_aug_start"}),
    ({"search": "year:2024", "tz": NY}, {"ny_2024_end"}), ({"search": "year:2026", "tz": NY}, {"ny_2026_start"}),
    ({"search": "year:2025", "tz": NY}, NY_2025),
    ({"search": "year:2024 year:2025", "tz": NY}, NY_2025 | {"ny_2024_end"}),
    ({"search": "year:2025", "tz": "UTC"}, (NY_2025 - {"ny_2025_end"}) | {"ny_2024_end"}),
    ({"start": "2025-08-01", "end": "2025-09-01", "tz": NY}, {"ny_aug_start"}),
    ({"start": "2025-07-01", "end": "2025-08-01", "tz": "UTC"}, set()),
    ({"start": "2025-01-01", "end": "2026-01-01", "tz": NY}, NY_2025),
    ({"start": "2025-03-03", "end": "2025-03-10", "tz": NY}, {"dst_spr_sun"}),
    ({"start": "2025-03-10", "end": "2025-03-17", "tz": NY}, {"dst_spr_mon"}),
    ({"start": "2025-10-27", "end": "2025-11-03", "tz": NY}, {"dst_fall_sun"}),
    ({"start": "2025-11-03", "end": "2025-11-10", "tz": NY}, {"dst_fall_mon"}),
    ({"start": "2026-01-01", "tz": NY}, {"ny_2026_start"}), ({"end": "2025-01-01", "tz": NY}, {"ny_2024_end"}),
])
def test_calendar_and_dst_boundaries(cal_user, kw, expected):
    uid, cur = cal_user
    assert _tracks(cur, uid, **kw) == expected


@pytest.mark.parametrize("start,end,tz", [
    ("2025-07-01", "2025-08-01", NY), (date(2025, 7, 1), date(2025, 8, 1), NY),
    (datetime(2025, 7, 31, 21, 0), datetime(2025, 8, 1, 0, 0), NY),
    ("2025-07-31T21:00:00", "2025-08-01T00:00:00", NY), ("2025-08-01T01:00:00Z", "2025-08-01T04:00:00Z", NY),
    (datetime(2025, 8, 1, 1, 0, tzinfo=timezone.utc), datetime(2025, 8, 1, 4, 0, tzinfo=timezone.utc), NY),
    ("2025-07-31T21:00:00-04:00", "2025-08-01T00:00:00-04:00", "UTC"),
    ("2025-08-01 01:00:00+00", "2025-08-01 04:00:00 UTC", NY),
])
def test_start_end_formats_and_half_open_bounds(cal_user, start, end, tz):
    uid, cur = cal_user
    assert _tracks(cur, uid, start=start, end=end, tz=tz) == {"ny_jul_end"}


@pytest.mark.parametrize("tz", ["UTC", NY, "Asia/Tokyo"])
def test_chart_buckets_drill_down_to_same_count(cal_user, tz):
    uid, cur = cal_user
    for period in ("month", "week"):
        hours = q.get_listening_time(cur, uid, period, tz)
        assert hours
        for b in hours:
            s = b["month"]
            e = s + timedelta(days=7) if period == "week" else date(s.year + (s.month == 12), s.month % 12 + 1, 1)
            assert len(_tracks(cur, uid, start=s.isoformat(), end=e.isoformat(), tz=tz)) == b["plays"]


def test_ignores_server_session_timezone(conn, cal_user):
    uid, cur = cal_user
    conn.execute("SET LOCAL TIME ZONE 'Pacific/Kiritimati'")
    assert _tracks(cur, uid, "month:july", tz=NY) == _tracks(cur, uid, start="2025-07-01", end="2025-08-01", tz=NY) == {"ny_jul_end"}
    assert _tracks(cur, uid, "year:2024", tz=NY) == {"ny_2024_end"}
