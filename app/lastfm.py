"""every Last.fm call lives here. the only file that talks to the outside."""

import os
import requests
from dotenv import load_dotenv

from app import demo

load_dotenv()
BASE_URL = "http://ws.audioscrobbler.com/2.0"
API_KEY = os.getenv("LASTFM_API_KEY")


class LastfmError(Exception):
    """a transient or unexpected Last.fm API or response-shape failure that the
    caller should retry rather than cache as an empty result."""


class LastfmUserNotFound(Exception):
    """the handle is not a real user (api error 6). kept distinct from a
    transport failure: a typo is permanent and becomes a 404, a network blip is
    transient and gets retried."""


def _call(method: str, key: str, **params) -> dict | None:
    """the object under `key` in one method's reply, or None when Last.fm does
    not know the user, artist or track. raises on transport, HTTP, other API
    errors and malformed replies."""
    r = requests.get(BASE_URL, params={
        "method": method, **params, "api_key": API_KEY, "format": "json"})
    try:
        payload = r.json()
    except ValueError as exc:
        r.raise_for_status()
        raise LastfmError("Last.fm returned invalid JSON") from exc

    # error 6 often comes with a 400 or 404 status, so look for it first
    if isinstance(payload, dict) and payload.get("error") == 6:
        return None
    r.raise_for_status()
    if not isinstance(payload, dict):
        raise LastfmError(f"Last.fm returned {type(payload).__name__}, expected object")
    if "error" in payload:
        message = payload.get("message") or "unknown error"
        raise LastfmError(f"Last.fm API error {payload['error']}: {message}")
    if not isinstance(payload.get(key), dict):
        raise LastfmError(f"Last.fm response missing {key!r} object")
    return payload[key]


def _items(container: dict, key: str) -> list[dict]:
    raw = container.get(key, [])
    if isinstance(raw, dict):
        raw = [raw]  # a single result comes back as a bare object, not a list
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise LastfmError(f"Last.fm response has malformed {key!r} list")
    return raw


def _named(container: dict | None, key: str) -> list[tuple[str, dict]]:
    """(name, item) for each item that has a name. [] for an unknown artist."""
    found = [(item["name"], item) for item in _items(container or {}, key) if item.get("name")]
    if not all(isinstance(name, str) for name, _ in found):
        raise LastfmError(f"Last.fm response has malformed {key} name")
    return found


def _parse_int(value: object, field: str, default: int = 0) -> int:
    if value in (None, ""):
        return default
    try:
        if isinstance(value, bool):
            raise TypeError
        return int(value)
    except (TypeError, ValueError) as exc:
        raise LastfmError(f"Last.fm response has malformed {field}") from exc


def getrecents(
    username: str, page: int = 1, limit: int = 1000, since: int | None = None
) -> tuple[list, int]:
    """one page of scrobbles as (tracks, total_pages). `since` (unix ts) asks
    only for newer plays, which is what makes the sync incremental. big pages
    are safe: paging follows the totalPages the response reports."""
    if username == demo.USERNAME:
        return demo.recent_tracks(page, limit, since)
    data = _call("user.getRecentTracks", "recenttracks", user=username, page=page, limit=limit,
                 **({} if since is None else {"from": since}))
    if data is None:
        raise LastfmUserNotFound(username)
    attr = data.get("@attr", {})
    if not isinstance(attr, dict):
        raise LastfmError("Last.fm response has malformed '@attr' object")

    tracks = [
        {
            "name": t["name"],
            "artist": t["artist"]["#text"],
            # empty album -> None, not "". otherwise every album-less single
            # shares "" and the binge query groups them into one fake album.
            "album": t.get("album", {}).get("#text") or None,
            "date": t["date"]["#text"],
            "uts": t["date"]["uts"],
        }
        for t in _items(data, "track")
        # the now-playing track has no date key yet. skip it, the next sync
        # picks it up once it is logged.
        if "date" in t
    ]
    return tracks, _parse_int(attr.get("totalPages", 1), "totalPages", default=1)


# the lookups below answer 0 or [] both for "nothing there" and for a name
# Last.fm does not know. the caller stores that, so it is not asked again.
# autocorrect lets Last.fm fix minor spelling to match.


def get_track_info(artist: str, track: str) -> int:
    """track length in ms."""
    data = _call("track.getInfo", "track", artist=artist, track=track, autocorrect=1)
    return _parse_int((data or {}).get("duration"), "track duration")


def get_artist_tags(artist: str) -> list[tuple[str, int]]:
    """genre tags as (tag, weight), where weight is Last.fm's 0-100 count. raw:
    blocklist and alias cleaning happen at read time."""
    data = _call("artist.getTopTags", "toptags", artist=artist, autocorrect=1)
    return [(name, _parse_int(item.get("count"), "tag count")) for name, item in _named(data, "tag")]


def get_similar_artists(artist: str, limit: int = 10) -> list[str]:
    """artists Last.fm considers similar, best match first.

    the only source of artists nobody here has played. everything else in the
    corpus arrives through scrobbles, so at low user counts candidates ("tagged
    artists you have not played") are empty by construction."""
    data = _call("artist.getSimilar", "similarartists", artist=artist, limit=limit, autocorrect=1)
    return [name for name, _ in _named(data, "artist")]


def get_artist_top_tracks(artist: str, limit: int = 10) -> list[str]:
    """an artist's globally most-played tracks, best first."""
    data = _call("artist.getTopTracks", "toptracks", artist=artist, limit=limit, autocorrect=1)
    return [name for name, _ in _named(data, "track")]


def get_loved_tracks(username: str, limit: int = 25) -> list[tuple[str, str]]:
    """a user's latest loved tracks as (artist_name, track_name) pairs."""
    if username == demo.USERNAME:
        return demo.loved_tracks(limit)
    data = _call("user.getLovedTracks", "lovedtracks", user=username, limit=limit, page=1)
    if data is None:
        raise LastfmUserNotFound(username)
    tracks: list[tuple[str, str]] = []
    for item in _items(data, "track")[:limit]:
        artist, track = item.get("artist"), item.get("name")
        if not isinstance(artist, dict):
            raise LastfmError("Last.fm response has malformed loved track artist")
        name = artist.get("#text") if artist.get("name") is None else artist["name"]
        if not isinstance(name, str) or not isinstance(track, str):
            raise LastfmError("Last.fm response has malformed loved track")
        if name.strip() and track.strip():
            tracks.append((name.strip(), track.strip()))
    return tracks
