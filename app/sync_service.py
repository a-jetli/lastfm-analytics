"""sync orchestration: when to pull from Last.fm, and doing it safely.

data is fresh for a day. a stale user's query, or a join, kicks off a background
sync through ensure_fresh(), which waits briefly so the response has something
to show. an hourly daemon thread sweeps everyone else plus the backfills.

two guards stop a user syncing twice at once: the in-process _active map, and a
postgres advisory lock for the cross-process case. the lock is tied to the
connection, so a crash cannot strand it.
"""

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from app import db, demo, lastfm, recommender
from app.queries import recommend as recommend_queries
from app.queries import sync as sync_queries

log = logging.getLogger(__name__)

# older than this and the next query re-syncs
SYNC_INTERVAL = timedelta(days=1)
# how far behind the high-water mark each sync re-reads. Last.fm stamps a play
# with when it started but lists it only once submitted, so a song playing during
# a sync, or an offline phone uploading later, lands behind the mark. two weeks is
# the oldest play Last.fm is reported to accept.
LATE_SCROBBLE_WINDOW = timedelta(days=14)
# how long an explicit join blocks before the sync finishes in the background.
# paid once, since reads use wait=False. long enough for the first page to land,
# then the status pill takes over.
WAIT_BUDGET_SECONDS = 4
# gap between any two Last.fm calls. serial calls at 4/s have never been throttled.
PAGE_PAUSE_SECONDS = 0.25
# scheduler wake interval, so a stale user is picked up within the hour
SCHEDULER_TICK_SECONDS = 60 * 60
# recommended artists cached per user by the maintenance recompute
RECOMMEND_TOP_N = 20
# latest loved tracks stored per user, refreshed at most once per UTC week
LOVED_TRACKS_LIMIT = 25
# two-key advisory lock namespace so loved-track syncs never collide with the
# single-key per-user scrobble advisory lock
_LOVES_LOCK_NS = 1001

# user_id -> the thread currently syncing them, in this process
_active: dict[int, threading.Thread] = {}
# user_id -> "pulling" (scrobbles) or "enriching" (durations and tags, the slow
# part), so the status endpoint can say what is happening instead of showing a
# frozen play count. shares _active_lock.
_phase: dict[int, str] = {}
_active_lock = threading.Lock()


def _set_phase(user_id: int, phase: str) -> None:
    with _active_lock:
        _phase[user_id] = phase


def sync_phase(user_id: int) -> str | None:
    """current sync stage for a user, or None if nothing is running."""
    with _active_lock:
        return _phase.get(user_id)


def _is_stale(last_synced_at) -> bool:
    return last_synced_at is None or datetime.now(timezone.utc) - last_synced_at > SYNC_INTERVAL


def _sync_since(last_synced_at) -> int | None:
    # None asks for the full history, for a user who has never finished a sync
    return last_synced_at and int((last_synced_at - LATE_SCROBBLE_WINDOW).timestamp())


def is_syncing(user_id: int) -> bool:
    """true if a sync thread for this user is running in this process.

    blind to other processes, where the advisory lock is the real guard. exact
    on a single-process deploy, which is what we run."""
    with _active_lock:
        thread = _active.get(user_id)
        return bool(thread and thread.is_alive())


def ensure_fresh(user_id: int, username: str, last_synced_at, force: bool = False,
                 wait: bool = True, sync_loves: bool = False) -> None:
    """kick a sync if the data is new, stale or forced, then block up to
    WAIT_BUDGET_SECONDS. force is an explicit Load press, and the sync stays
    incremental so it is cheap anyway.

    wait=False never blocks, which is what analytics reads use. the budget is
    paid once on the join, or a page fetching a dozen panels would pay it a
    dozen times and take half a minute to load."""
    workers = []
    with _active_lock:
        running = _active.get(user_id)
        if running and running.is_alive():
            # already in flight, so wait on it below rather than start a second
            workers.append(running)
        elif force or _is_stale(last_synced_at):
            thread = threading.Thread(
                target=_run_sync, args=(user_id, username, _sync_since(last_synced_at)), daemon=True
            )
            _active[user_id] = thread
            thread.start()
            workers.append(thread)
    if sync_loves:
        loves = threading.Thread(target=_run_loves_sync, args=(user_id, username), daemon=True)
        loves.start()
        workers.append(loves)

    if wait:
        deadline = time.monotonic() + WAIT_BUDGET_SECONDS
        for worker in workers:
            worker.join(timeout=max(0, deadline - time.monotonic()))


def _run_loves_sync(user_id: int, username: str) -> None:
    """refresh a user's latest loved tracks at most once per Monday-UTC week.
    closing the connection releases the session advisory lock automatically."""
    try:
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s, %s)", (_LOVES_LOCK_NS, user_id))
            if not cur.fetchone()[0]:
                return
            due = sync_queries.loves_due(cur, user_id)
            conn.commit()  # close read tx before waiting on HTTP
            if not due:
                return
            tracks = lastfm.get_loved_tracks(username, limit=LOVED_TRACKS_LIMIT)
            sync_queries.replace_loved_tracks(cur, user_id, tracks)
            conn.commit()
    except lastfm.LastfmUserNotFound:
        log.warning("Last.fm no longer knows user_id=%s (%s) while syncing loves", user_id, username)
    except Exception:
        log.exception("loved-tracks sync failed for user_id=%s", user_id)


def join(username: str, force: bool = False, wait: bool = True) -> tuple[int, bool]:
    """resolve `username` to a user id, creating and syncing on first sight.
    returns (user_id, is_new).

    a new handle is checked against Last.fm before its row is created, so a typo
    leaves no phantom user. a transient outage during that check is swallowed
    rather than blocking the join on a blip.
    """
    username = username.strip().lower()
    with db.get_connection() as conn, conn.cursor() as cur:
        row = sync_queries.get_user(cur, username)
    if row:
        user_id, last_synced_at = row
        ensure_fresh(
            user_id, username, last_synced_at, force=force, wait=wait, sync_loves=force
        )
        return user_id, False

    try:
        lastfm.getrecents(username, page=1, limit=1)
    except lastfm.LastfmUserNotFound:
        raise
    except Exception:
        log.warning("could not pre-validate %s against Last.fm; joining anyway", username)

    with db.get_connection() as conn, conn.cursor() as cur:
        user_id = sync_queries.create_user(cur, username)
    ensure_fresh(user_id, username, None, force=True, wait=wait, sync_loves=force)
    return user_id, True


def _run_sync(user_id: int, username: str, since: int | None) -> None:
    """background worker: fetch pages, store them, advance the high-water mark.
    runs on its own connection so its commits are visible to live queries."""
    try:
        with db.get_connection() as conn, conn.cursor() as cur:
            # cross-process guard: one process per user at a time. a failure
            # closes the connection, which drops the lock too.
            cur.execute("SELECT pg_try_advisory_lock(%s)", (user_id,))
            if not cur.fetchone()[0]:
                return  # another process already holds it
            _set_phase(user_id, "pulling")
            if username == demo.USERNAME:
                _store_demo_facts(cur)
            _paginate(conn, cur, user_id, username, since)
            cur.execute("SELECT pg_advisory_unlock(%s)", (user_id,))
        # enrich the new tracks right away, still on this thread, so /hours and
        # the genre views work after a fresh sync. one Last.fm call per new
        # track and artist makes this the slow stage, hence its own phase.
        _set_phase(user_id, "enriching")
        _backfill_durations(user_id)
        _backfill_artist_tags(user_id)
    except lastfm.LastfmUserNotFound:
        # the handle was deleted or renamed, so leave what is there. typos are
        # caught in join() and never get here.
        log.warning("Last.fm no longer knows user_id=%s (%s)", user_id, username)
    except Exception:
        # a failed sync leaves last_synced_at alone, so the user stays stale and
        # the next query retries. a background error must never take the app down.
        log.exception("sync failed for user_id=%s", user_id)
    finally:
        # only if we are still the current entry
        with _active_lock:
            if _active.get(user_id) is threading.current_thread():
                del _active[user_id]
                _phase.pop(user_id, None)


def _paginate(conn, cur, user_id: int, username: str, since: int | None) -> None:
    """walk pages newest first, committing each one so recent plays appear
    during the loading window. the mark moves only at the end, and to the start
    time. see update_last_synced for why."""
    started_at = datetime.now(timezone.utc)
    tracks, total_pages = lastfm.getrecents(username, page=1, since=since)
    _store_page(conn, cur, user_id, tracks)
    for page in range(2, total_pages + 1):
        tracks, _ = lastfm.getrecents(username, page=page, since=since)
        _store_page(conn, cur, user_id, tracks)
        time.sleep(PAGE_PAUSE_SECONDS)

    sync_queries.update_last_synced(cur, user_id, started_at)
    conn.commit()


def _store_demo_facts(cur) -> None:
    """lengths and genres for the made-up listener's songs, so the backfills
    below find nothing to ask Last.fm about."""
    for entry in demo.SONGS:
        artist = entry["artist"]
        for tag, weight in entry["tags"]:
            sync_queries.insert_artist_tag(cur, artist, tag, weight)
        for title, _, length_ms in entry["songs"]:
            sync_queries.insert_track_duration(cur, artist, title, length_ms)


def _store_page(conn, cur, user_id: int, tracks: list) -> None:
    for track in tracks:
        sync_queries.insert_scrobble(cur, user_id, track)
    conn.commit()


# periodic background refresh. no external cron.


def start_scheduler() -> None:
    """start the hourly maintenance loop, called on app startup. daemon thread,
    so it lives exactly as long as the process."""
    threading.Thread(target=_scheduler_loop, name="daily-sync", daemon=True).start()


def _scheduler_loop() -> None:
    # sleep first so a fresh boot, or a short test run, does not immediately
    # hammer Last.fm
    while True:
        time.sleep(SCHEDULER_TICK_SECONDS)
        try:
            _maintenance_pass()
        except Exception:
            log.exception("scheduled maintenance pass failed")


def _maintenance_pass() -> None:
    """one maintenance pass per scheduler tick.

    order matters: sync first so new tracks and artists exist before enrichment
    looks for them, recommendations after the tags they score against, top
    tracks last so newly recommended artists get songs too.

    every step is incremental (the work list is rows not yet enriched) and global
    (one lookup per artist or track, shared across users), so the corpus grows
    from what people actually play. no crawler.
    """
    _sync_all_stale()
    _backfill_durations()
    _backfill_artist_tags()
    _widen_candidate_pool()  # before recommendations, it is what they score against
    _refresh_recommendations()
    _backfill_top_tracks()


def _look_up(cur, items, fetch, store, what: str) -> None:
    """ask Last.fm about each item and store the answer, one commit each, so an
    interrupted pass keeps its progress. a failed lookup is not stored, so the
    next pass retries it, and it never stops the rest."""
    for item in items:
        try:
            found = fetch(*item)
        except Exception:
            log.exception("%s fetch failed for %s", what, " - ".join(item))
            continue
        finally:
            time.sleep(PAGE_PAUSE_SECONDS)
        store(cur, *item, found)
        cur.connection.commit()


# an empty answer is stored as one blank row, meaning "asked, nothing there", so
# the work lists stop returning it


def _store_tags(cur, artist_name: str, tags: list[tuple[str, int]]) -> None:
    for tag, weight in tags or [("", 0)]:
        sync_queries.insert_artist_tag(cur, artist_name, tag, weight)


def _store_top_tracks(cur, artist_name: str, tracks: list[str]) -> None:
    for rank, track_name in enumerate(tracks, start=1) if tracks else [(0, "")]:
        recommend_queries.insert_top_track(cur, artist_name, track_name, rank)


def _widen_candidate_pool() -> None:
    """pull in artists nobody here has played, so there is something to recommend.

    asks who is similar to every user's seeds and recent favorites, then fetches
    tags for any answer that is new to the corpus."""
    with db.get_connection() as conn, conn.cursor() as cur:
        _look_up(
            cur, [(seed,) for seed in recommend_queries.get_artists_missing_similars(cur)],
            lambda seed: lastfm.get_similar_artists(seed, limit=recommend_queries.SIMILAR_PER_ARTIST),
            recommend_queries.insert_artist_similars, "similar-artist",
        )
        candidates = recommend_queries.get_cached_similar_candidates(cur)
        unknown = recommend_queries.filter_unknown_artists(cur, candidates)
        _look_up(cur, [(name,) for name in unknown], lastfm.get_artist_tags, _store_tags, "tag")


# pass user_id right after a sync, omit it for the sweep


def _backfill_durations(user_id: int | None = None) -> None:
    with db.get_connection() as conn, conn.cursor() as cur:
        _look_up(cur, sync_queries.get_tracks_missing_durations(cur, user_id),
                 lastfm.get_track_info, sync_queries.insert_track_duration, "duration")


def _backfill_artist_tags(user_id: int | None = None) -> None:
    with db.get_connection() as conn, conn.cursor() as cur:
        _look_up(cur, sync_queries.get_artists_missing_tags(cur, user_id),
                 lastfm.get_artist_tags, _store_tags, "tag")


def _backfill_top_tracks() -> None:
    with db.get_connection() as conn, conn.cursor() as cur:
        _look_up(cur, recommend_queries.get_artists_missing_top_tracks(cur),
                 lastfm.get_artist_top_tracks, _store_top_tracks, "top-tracks")


def _refresh_recommendations() -> None:
    """recompute every user's cached artist recommendations. the corpus and its
    vectors are built once and shared, the rest runs per user."""
    with db.get_connection() as conn, conn.cursor() as cur:
        corpus: dict[str, dict[str, float]] = {}
        for artist_name, tag, weight in recommend_queries.get_tag_corpus(cur):
            corpus.setdefault(artist_name, {})[tag] = float(weight)
        artist_vectors = recommender.build_artist_vectors(corpus, recommender.compute_idf(corpus))
        tagged = {a.lower() for a, vec in artist_vectors.items() if any(vec.values())}

        for user_id in recommend_queries.get_all_user_ids(cur):
            plays = recommend_queries.get_user_play_counts(cur, user_id)
            all_time = {a: total for a, total, _ in plays}
            recent = {a: n for a, _, n in plays if n > 0}
            loved = dict(recommend_queries.get_user_loved_artists(cur, user_id))
            feedback = recommend_queries.get_feedback(cur, user_id)
            seeds = [a for a, verdict in feedback if verdict == "seed"]
            blocked = {a for a, verdict in feedback if verdict == "block"}

            lifetime_vector = recommender.build_user_vector(
                all_time, artist_vectors, loved_counts=loved, blocked=blocked,
                include_loved_only=True,
            )
            recent_vector = recommender.build_user_vector(
                recent, artist_vectors, loved_counts=loved, blocked=blocked,
            )
            similars = recommend_queries.get_artist_similars(
                cur, [s for s in seeds if s.lower() not in tagged]
            )
            seed_vector, direct_matches = recommender.build_seed_profile(
                seeds, artist_vectors, artist_similars=similars, blocked=blocked
            )
            if not (lifetime_vector or recent_vector or seed_vector or direct_matches):
                continue

            ranked = recommender.recommend(
                lifetime_vector,
                artist_vectors,
                already_played=set(all_time) | set(seeds) | blocked,
                k=RECOMMEND_TOP_N,
                seed_vector=seed_vector,
                recent_vector=recent_vector,
                direct_seed_matches=direct_matches,
            )
            recommend_queries.replace_recommendations(cur, user_id, ranked)
            conn.commit()  # per user, so a crash keeps earlier users' results


def _sync_all_stale() -> None:
    """sync every user whose data is over a day old, one at a time.

    reuses the same incremental sync and advisory lock as on-demand syncs, so a
    scheduled pass and a live query cannot double-fetch each other."""
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, lastfm_username, last_synced_at FROM users")
        users = cur.fetchall()
    for user_id, username, last_synced_at in users:
        if _is_stale(last_synced_at):
            _run_sync(user_id, username, _sync_since(last_synced_at))


if __name__ == "__main__":
    # one maintenance pass now instead of waiting an hour for the scheduler.
    # use it after a deploy or a fresh join so recommendations and genre data do
    # not sit empty. safe to re-run any time, every step is idempotent.
    # `python -m app.sync_service`, or in the container
    # `docker compose exec app python -m app.sync_service`.
    logging.basicConfig(level=logging.INFO)
    log.info("running one maintenance pass on demand")
    _maintenance_pass()
    log.info("maintenance pass complete")
