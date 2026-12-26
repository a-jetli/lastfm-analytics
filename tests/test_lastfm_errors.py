from functools import partial
import json

import pytest
import requests

from app import lastfm

TRACK = partial(lastfm.get_track_info, "A", "T")
TAGS = partial(lastfm.get_artist_tags, "A")
SIMILAR = partial(lastfm.get_similar_artists, "A")
TOP_TRACKS = partial(lastfm.get_artist_top_tracks, "A")
RECENTS = partial(lastfm.getrecents, "alice")
METADATA = [(TRACK, 0), (TAGS, []), (SIMILAR, []), (TOP_TRACKS, [])]
ALL_CALLS = [TRACK, TAGS, SIMILAR, TOP_TRACKS, RECENTS]


def _stub(monkeypatch, status: int, body: object) -> None:
    r = requests.Response()
    r.status_code, r.url = status, lastfm.BASE_URL
    r._content = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    monkeypatch.setattr(requests, "get", lambda *a, **kw: r)


@pytest.mark.parametrize("call", ALL_CALLS)
@pytest.mark.parametrize("status,body,exc", [
    (429, {"error": 29, "message": "Rate limit"}, requests.HTTPError), (500, {"error": 8, "message": "Failed"}, requests.HTTPError),
    (502, "<html>502</html>", requests.HTTPError), (404, "Not Found", requests.HTTPError),
    (200, {"error": 29, "message": "Rate limit"}, lastfm.LastfmError), (200, {"error": 16, "message": "Temporary"}, lastfm.LastfmError),
    *((200, bad, lastfm.LastfmError) for bad in ("<html>oops</html>", "", [], None, {}, {"unexpected": {}})),
])
def test_http_api_and_envelope_errors_raise(monkeypatch, call, status, body, exc):
    _stub(monkeypatch, status, body)
    with pytest.raises(exc):
        call()


def test_network_errors_propagate(monkeypatch):
    def fail(*a, **kw):
        raise requests.ConnectionError("network down")
    monkeypatch.setattr(requests, "get", fail)
    for call in ALL_CALLS:
        with pytest.raises(requests.ConnectionError):
            call()


@pytest.mark.parametrize("call,body", [
    (TRACK, {"track": None}), (TRACK, {"track": {"duration": "bad"}}),
    (TRACK, {"track": {"duration": True}}), (TAGS, {"toptags": None}),
    (TAGS, {"toptags": {"tag": "bad"}}), (TAGS, {"toptags": {"tag": [{"name": "rock", "count": "bad"}]}}),
    (SIMILAR, {"similarartists": None}), (SIMILAR, {"similarartists": {"artist": ["B"]}}),
    (TOP_TRACKS, {"toptracks": None}), (TOP_TRACKS, {"toptracks": {"track": "bad"}}),
    (RECENTS, {"recenttracks": None}), (RECENTS, {"recenttracks": {"track": "bad"}}),
])
def test_malformed_inner_shapes_raise(monkeypatch, call, body):
    _stub(monkeypatch, 200, body)
    with pytest.raises(lastfm.LastfmError):
        call()


@pytest.mark.parametrize("status", [200, 400, 404])
def test_error_6_unknown_entities(monkeypatch, status):
    _stub(monkeypatch, status, {"error": 6, "message": "Not found"})
    for call, empty in METADATA:
        assert call() == empty
    with pytest.raises(lastfm.LastfmUserNotFound):
        RECENTS()


@pytest.mark.parametrize("call,body,expected", [
    (TRACK, {"track": {"duration": "0"}}, 0), (TRACK, {"track": {"duration": ""}}, 0),
    (TRACK, {"track": {"name": "S"}}, 0), (TRACK, {"track": {"duration": "215000"}}, 215000),
    (TAGS, {"toptags": {"tag": []}}, []), (TAGS, {"toptags": {"@attr": {"artist": "A"}}}, []),
    (TAGS, {"toptags": {"tag": {"name": "ambient", "count": "90"}}}, [("ambient", 90)]),
    (TAGS, {"toptags": {"tag": [{"name": "rock", "count": "80"}, {"name": "indie"}]}}, [("rock", 80), ("indie", 0)]),
    (SIMILAR, {"similarartists": {"artist": []}}, []), (SIMILAR, {"similarartists": {"artist": {"name": "BoC"}}}, ["BoC"]),
    (SIMILAR, {"similarartists": {"artist": [{"name": "X"}, {"name": "Y"}]}}, ["X", "Y"]),
    (TOP_TRACKS, {"toptracks": {"@attr": {"artist": "A"}}}, []), (TOP_TRACKS, {"toptracks": {"track": {"name": "One"}}}, ["One"]),
    (TOP_TRACKS, {"toptracks": {"track": [{"name": "One"}, {"name": "Two"}]}}, ["One", "Two"]),
    (RECENTS, {"recenttracks": {"@attr": {"totalPages": "0"}, "track": []}}, ([], 0)),
    (RECENTS, {"recenttracks": {"@attr": {"totalPages": "2"}, "track": [
        {"name": "Live", "artist": {"#text": "A"}, "album": {"#text": ""}, "@attr": {"nowplaying": "true"}},
        {"name": "Done", "artist": {"#text": "A"}, "album": {"#text": ""}, "date": {"#text": "d", "uts": "1797681600"}},
    ]}}, ([{"name": "Done", "artist": "A", "album": None, "date": "d", "uts": "1797681600"}], 2)),
])
def test_valid_empty_and_success_responses(monkeypatch, call, body, expected):
    _stub(monkeypatch, 200, body)
    assert call() == expected
