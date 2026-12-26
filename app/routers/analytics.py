"""insight endpoints. no sql here: each route resolves the username, refreshes
stale data, runs one function from app/queries, and returns the rows. dict_row
makes the rows json-shaped.

all reads except /feedback, which is where a user tells the recommender it got
one wrong. it lives here rather than with the sync writes because it belongs to
the same resource as /recommendations.

shared parameters: ?tz= is the listener's iana zone, because a day has to be
theirs. ?days= is the range picker, 0 for all time. ?period= is day, week or
month."""

from contextlib import contextmanager
from typing import Annotated
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from psycopg import IsolationLevel
from psycopg.rows import dict_row
from pydantic import AfterValidator

from app import db, lastfm, sync_service
from app.queries import analytics as q
from app.queries import habits as q_habits
from app.queries import recommend as q_recommend

router = APIRouter(prefix="/analytics", tags=["analytics"])


def _valid_zone(name: str) -> str:
    """fall back to utc. postgres raises on an unknown zone, which would turn a
    junk ?tz= into a 500."""
    try:
        ZoneInfo(name)
        return name
    except Exception:
        return "UTC"


Zone = Annotated[str, AfterValidator(_valid_zone)]
# capped at 5 years so a hand-typed ?days=99999999 cannot make postgres reject
# the interval. negative means all time.
Days = Annotated[int, AfterValidator(lambda days: max(0, min(days, 1826)))]


@contextmanager
def _user_cursor(username: str, snapshot: bool = False):
    """(cursor, user_id), or a 404 for an unknown user.

    `snapshot` makes every query in the request see the same moment, so a sync
    landing halfway through can't make two of its numbers disagree."""
    with db.get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        if snapshot:
            conn.isolation_level = IsolationLevel.REPEATABLE_READ
        user = q.get_user(cur, username)
        if user is None:
            raise HTTPException(status_code=404, detail=f"{username} not joined yet")
        # never waits. a page load fans out to a dozen of these, so waiting would
        # charge the budget once per panel. POST /sync pays it once instead.
        sync_service.ensure_fresh(
            user["id"], username.strip().lower(), user["last_synced_at"], wait=False)
        yield cur, user["id"]


@router.get("/{username}/totals")
def totals(username: str, tz: Zone = "UTC", days: Days = 0):
    with _user_cursor(username, snapshot=True) as (cur, user_id):
        return q.get_totals(cur, user_id, days, tz)


@router.get("/{username}/habits")
def habits(username: str, tz: Zone = "UTC"):
    # comebacks, growers and so on, always from the whole history
    with _user_cursor(username) as (cur, user_id):
        return q_habits.get_habits(cur, user_id, tz)


@router.get("/{username}/highlights")
def highlights(username: str, days: Days = 0):
    with _user_cursor(username, snapshot=True) as (cur, user_id):
        return q.get_highlights(cur, user_id, days)


@router.get("/{username}/export.csv")
def export_csv(username: str):
    # Export committed history only; a download should not start a sync.
    with db.get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        user = q.get_user(cur, username)
        if user is None:
            raise HTTPException(status_code=404, detail=f"{username} not joined yet")

    def stream():
        # A UTF-8 BOM lets Excel recognize non-English names on direct opening.
        yield b"\xef\xbb\xbf"
        with db.get_connection() as conn, conn.cursor() as cur:
            with q.export_scrobbles(cur, user["id"]) as copy:
                for chunk in copy:
                    yield bytes(chunk)

    filename = quote(username.strip().lower() + "-scrobbles.csv", safe="")
    return StreamingResponse(
        stream(), media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


@router.get("/{username}/streaks")
def streaks(username: str, tz: Zone = "UTC"):
    with _user_cursor(username) as (cur, user_id):
        return q.get_streaks(cur, user_id, tz)


@router.get("/{username}/discovery")
def discovery(username: str, tz: Zone = "UTC"):
    with _user_cursor(username) as (cur, user_id):
        return q.get_discovery(cur, user_id, tz)


@router.get("/{username}/loyalty")
def loyalty(username: str, tz: Zone = "UTC", days: Days = 0):
    with _user_cursor(username) as (cur, user_id):
        return q.get_loyalty(cur, user_id, tz, days)


@router.get("/{username}/clock")
def clock(username: str, tz: Zone = "UTC", days: Days = 365, period: str = "day"):
    # the listening heatmap, one column per period
    with _user_cursor(username) as (cur, user_id):
        return q.get_listening_clock(cur, user_id, tz, days, period)


@router.get("/{username}/genre-clock")
def genre_clock(username: str, tz: Zone = "UTC", days: Days = 0):
    with _user_cursor(username) as (cur, user_id):
        return q.get_genre_clock(cur, user_id, tz, days)


@router.get("/{username}/summary")
def summary(username: str, tz: Zone = "UTC"):
    with _user_cursor(username) as (cur, user_id):
        return q.get_monthly_summary(cur, user_id, tz)


@router.get("/{username}/compatibility/{other}")
def compatibility(username: str, other: str):
    # `other` can be brand new: join() pulls them in on demand, waiting briefly
    # for a first page, which is what the "enter any username" promise needs
    try:
        a_id, _ = sync_service.join(username, wait=False)
        b_id, _ = sync_service.join(other, wait=True)
    except lastfm.LastfmUserNotFound as unknown:
        raise HTTPException(status_code=404, detail=f"No Last.fm user named '{unknown}'.")
    with db.get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        data = q.get_compatibility(cur, a_id, b_id)
    # genres need the tag backfill, which runs after the first-page wait. tell
    # the page when either side is still syncing, so a thin first result does
    # not read as final.
    pending = sync_service.is_syncing(a_id) or sync_service.is_syncing(b_id)
    return {"user_a": username, "user_b": other, "pending": pending, **data}


@router.get("/{username}/binges")
def binges(username: str, min_plays: int = 6, days: Days = 0, tz: Zone = "UTC"):
    with _user_cursor(username) as (cur, user_id):
        return q.get_binges(cur, user_id, min_plays, days, tz)


@router.get("/{username}/song-binges")
def song_binges(username: str, min_plays: int = 5, days: Days = 0, tz: Zone = "UTC"):
    with _user_cursor(username) as (cur, user_id):
        return q.get_song_binges(cur, user_id, min_plays, days, tz)


@router.get("/{username}/tag-shift")
def tag_shift(username: str, period: str = "month", tz: Zone = "UTC", days: Days = 0):
    with _user_cursor(username) as (cur, user_id):
        return q.get_tag_shift(cur, user_id, period, tz, days)


@router.get("/{username}/hours")
def hours(username: str, period: str = "month", tz: Zone = "UTC", days: Days = 0):
    # from stored track lengths. those arrive through the periodic backfill, so
    # a period reads 0 hours until it runs.
    with _user_cursor(username) as (cur, user_id):
        return q.get_listening_time(cur, user_id, period, tz, days)


@router.get("/{username}/recommendations")
def recommendations(username: str):
    # from precomputed caches, all empty until the maintenance pass has run once
    with _user_cursor(username) as (cur, user_id):
        return {
            "artists": q_recommend.get_recommendations(cur, user_id),
            "songs_from_favorites": q_recommend.get_song_recs_favorites(cur, user_id),
            "songs_from_new_artists": q_recommend.get_song_recs_discovery(cur, user_id),
            "feedback": q_recommend.get_feedback(cur, user_id),
        }


@router.post("/{username}/feedback")
def set_feedback(username: str, artist: str, verdict: str):
    # ?verdict=seed ("more like this") or block ("not interested"). ?artist= is
    # a query param because names contain slashes.
    if verdict not in ("seed", "block"):
        raise HTTPException(status_code=400, detail="verdict must be seed or block")
    if not artist.strip():
        raise HTTPException(status_code=400, detail="artist is required")
    with _user_cursor(username) as (cur, user_id):
        q_recommend.set_feedback(cur, user_id, artist, verdict)
        # the next pass keeps a blocked artist out of the rebuild. evicting it
        # here is what makes the click take effect now.
        if verdict == "block":
            q_recommend.drop_recommendation(cur, user_id, artist)
    return {"artist_name": artist, "verdict": verdict}


@router.delete("/{username}/feedback")
def unset_feedback(username: str, artist: str):
    # the artist goes back to being judged on plays, and a blocked one can
    # reappear after the next pass
    with _user_cursor(username) as (cur, user_id):
        q_recommend.clear_feedback(cur, user_id, artist)
    return {"artist_name": artist, "verdict": None}


@router.get("/{username}/artists")
def artists(username: str, days: Days = 0):
    with _user_cursor(username) as (cur, user_id):
        return q.get_artists(cur, user_id, days)


@router.get("/{username}/artist")
def artist_detail(username: str, name: str, tz: Zone = "UTC", days: Days = 0,
                  period: str = "month"):
    # one artist's page. ?days= scopes the listener's side of it.
    with _user_cursor(username, snapshot=True) as (cur, user_id):
        return q.get_artist_detail(cur, user_id, name, tz, days, period)


@router.get("/{username}/scrobbles")
def scrobbles(username: str, search: str = "", limit: int = 50, offset: int = 0,
              sort: str = "listened_at", dir: str = "desc",
              start: str = "", end: str = "", tz: Zone = "UTC",
              artist: str | None = None, track: str | None = None,
              album: str | None = None, days: Days = 0):
    # browsable, sortable play history. ?search= takes field terms plus bare
    # text, ?start=&end= is the chart drill-down. total counts every match, not
    # this page, so Next disables exactly.
    limit, offset = max(1, min(limit, 200)), max(0, offset)
    exact = dict(artist=artist, track=track, album=album, days=days)
    with _user_cursor(username, snapshot=True) as (cur, user_id):
        rows = q.get_scrobbles(cur, user_id, search, limit, offset, sort, dir,
                               start, end, tz, **exact)
        total = q.count_scrobbles(cur, user_id, search, start, end, tz, **exact)
    return {"total": total, "limit": limit, "offset": offset, "rows": rows}


@router.get("/{username}/genre")
def genre(username: str, tag: str):
    with _user_cursor(username) as (cur, user_id):
        return q.get_genre_tracks(cur, user_id, tag)
