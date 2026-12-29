"""A repeatable listening history for visitors without a Last.fm account."""

import json
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from random import Random
from zoneinfo import ZoneInfo

USERNAME = "demo"
# Editing this file or the catalog changes past plays. Clear and reload existing demo accounts.
SONGS: list[dict] = json.loads(Path(__file__).with_name("demo_songs.json").read_text())
HOLIDAYS = ((1, 1), (12, 25))
LOCAL = ZoneInfo("America/New_York")
CORE = [a for a in SONGS if a["group"] == "core" and len(a["songs"]) >= 8]
TAIL = [a for a in SONGS if a not in CORE]
FAVORITES = Random("favorites").sample(CORE, 8)
SEASONS = [
    [a for a in CORE if any(tag.lower() == genre for tag, _ in a["tags"])]
    for genre in ("rock", "indie", "hip-hop", "electronic")
]


def loved_tracks(limit=25) -> list[tuple[str, str]]:
    songs = [(a["artist"], title) for a in CORE for title, _, _ in a["songs"]]
    Random("loved").shuffle(songs)
    return songs[:limit]


def _story(artist):
    rng = Random(artist["artist"])
    cycle = rng.randint(420, 900)
    start = rng.randrange(cycle)
    plays = {}
    kind = rng.choice(["favorite", "grower", "return", "single"])
    if len(artist["songs"]) == 1:
        plays = {i: rng.randint(1, 2) for i in range(rng.randint(13, 23))}
    elif kind == "single":
        plays[0] = rng.randint(1, 5)
    else:
        if kind == "grower":
            plays[-rng.randint(180, 330)] = rng.randint(1, 4)
        if kind == "return":
            gap = rng.randint(65, 170)
            plays[-gap] = plays[1 - gap] = rng.randint(3, 5)
        for i in range(rng.randint(5, 10)):
            plays[i] = rng.randint(3, 8)
        for i in rng.sample(range(12, 65), rng.randint(2, 7)):
            plays[i] = rng.randint(1, 3)
    return artist, cycle, {(start + i) % cycle: n for i, n in plays.items()}


STORIES = [_story(a) for a in TAIL]


def _discoveries(day):
    for artist, cycle, plays in STORIES:
        count = plays.get(day.toordinal() % cycle, 0)
        size = len(artist["songs"])
        if size == 1:
            size = 2
        while count > 0:
            yield artist, min(count, size)
            count -= size


def _rotation(day, rng):
    month = f"{day.year}-{day.month}"
    roll = rng.random()
    if roll < .19:
        return Random(month).choice(CORE)
    if roll < .51:
        return rng.choice(FAVORITES)
    if roll < .73:
        return rng.choice(SEASONS[(day.month % 12) // 3])
    return rng.choice(CORE)


def _run(artist, count, rng):
    songs = artist["songs"].copy()
    if len(songs) == 1:
        songs *= count
    rng.shuffle(songs)
    albums = {album: i for i, (_, album, _) in enumerate(songs)}
    songs.sort(key=lambda song: albums[song[1]])
    for title, album, length in songs[:count]:
        yield artist["artist"], title, album, length


def _queue(day, rng, extras, late, marathon):
    artist = _rotation(day, rng)
    queue = list(_run(artist, rng.randint(4, 12), rng))
    if extras:
        queue.extend(_run(*extras.pop(), rng))
    if late or marathon:
        others = [a for a in CORE if a != artist]
        rng.shuffle(others)
        target = (5.25 if marathon else 1.1) * 3_600_000
        while others and sum(track[3] for track in queue) < target:
            queue.extend(_run(others.pop(), 9, rng))
    return queue


@lru_cache(maxsize=800)
def _day(day):
    rng = Random(day.isoformat())
    if (day.month, day.day) in HOLIDAYS or rng.random() < .038:
        return []

    hours = [(10, 12), (14, 16), (18, 21)] if day.weekday() >= 5 else [
        (7, 9), (10, 12), (13, 15), (17, 21)
    ]
    if day.weekday() in (4, 5):
        hours.append((23, 23))
    sessions = [rng.randint(*span) for span in hours if rng.random() < .8] or [hours[0][0]]
    extras = list(_discoveries(day))
    weekly = Random(f"repeat {day.toordinal() // 7}")
    artist = weekly.choice(CORE)
    repeat = (artist["artist"], *weekly.choice(artist["songs"]))
    repeats = rng.choice([0, 0, 1, 2, 2, 3, 4])
    favorite_session = rng.choice(sessions)
    tomorrow = day + timedelta(days=1)
    end_hour = 0 if (tomorrow.month, tomorrow.day) in HOLIDAYS else 3
    cutoff = datetime(tomorrow.year, tomorrow.month, tomorrow.day, end_hour, tzinfo=LOCAL)
    cutoff = int(cutoff.timestamp())
    plays = []
    available = 0
    for hour in sessions:
        late = hour == 23
        minute = rng.randint(25 if late else 0, 59)
        start = datetime(day.year, day.month, day.day, hour, minute, tzinfo=LOCAL)
        stamp = max(available, int(start.timestamp()))
        marathon = hour < 13 and hour == sessions[0] and rng.random() < .025
        queue = _queue(day, rng, extras, late, marathon)
        if hour == favorite_session:
            pos = rng.randrange(len(queue) + 1)
            queue[pos:pos] = [repeat] * repeats
        for name, title, album, length in queue:
            if stamp >= cutoff:
                return plays
            plays.append((stamp, name, title, album))
            stamp += (length + 999) // 1000 + rng.randint(1, 12)
        available = stamp + 21 * 60
    return plays


def recent_tracks(page=1, limit=1000, since=None, now=None) -> tuple[list[dict], int]:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if since is None:
        since = (now - timedelta(days=730)).timestamp()
    day = now.astimezone(LOCAL).date()
    # Friday and Saturday sessions can spill into the next morning.
    first = datetime.fromtimestamp(since, LOCAL).date() - timedelta(days=1)
    end = now.timestamp()
    plays = []
    while day >= first:
        plays.extend(p for p in reversed(_day(day)) if since <= p[0] <= end)
        day -= timedelta(days=1)

    tracks = []
    for stamp, artist, title, album in plays[(page - 1) * limit:page * limit]:
        tracks.append({
            "name": title,
            "artist": artist,
            "album": album or None,
            "date": datetime.fromtimestamp(stamp, timezone.utc).strftime("%d %b %Y, %H:%M"),
            "uts": str(stamp),
        })
    return tracks, max(1, (len(plays) + limit - 1) // limit)
