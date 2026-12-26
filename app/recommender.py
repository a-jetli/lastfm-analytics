"""recommender math: pure functions over sparse {tag: value} dicts. no numpy,
no db. reads and caching live in sync_service and queries/recommend.py.

blends recent and lifetime tag similarity in one list, boosts loved artists
modestly, falls back to cached similar artists when a seed lacks usable tags,
and diversifies a bounded shortlist with a deterministic soft penalty.
"""

import math
from collections import defaultdict

SEED_WEIGHT = 0.5
RECENT_WEIGHT = 0.4
LOVED_BOOST_SCALE = 0.25
LOVED_BOOST_CAP = 0.5
LOVED_ONLY_WEIGHT = 0.5
DIVERSITY_PENALTY = 0.25
DIVERSITY_SHORTLIST_FACTOR = 5
DIVERSITY_SHORTLIST_MIN = 100
SIMILAR_RANK_DECAY = 0.1


def compute_idf(corpus: dict[str, dict[str, float]]) -> dict[str, float]:
    """idf per tag = log(total_artists / artists_with_the_tag)."""
    n_artists = len(corpus)
    if not n_artists:
        return {}
    doc_freq: dict[str, int] = defaultdict(int)
    for tags in corpus.values():
        for tag in tags:
            doc_freq[tag] += 1
    return {tag: math.log(n_artists / freq) for tag, freq in doc_freq.items()}


def build_artist_vectors(
    corpus: dict[str, dict[str, float]], idf: dict[str, float]
) -> dict[str, dict[str, float]]:
    """raw tag weights -> tf-idf vector {tag: tf * idf}."""
    vectors: dict[str, dict[str, float]] = {}
    for artist, tags in corpus.items():
        total = sum(tags.values())
        if total == 0:
            continue
        vectors[artist] = {tag: (w / total) * idf[tag] for tag, w in tags.items()}
    return vectors


def _dot(a: dict[str, float], b: dict[str, float]) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(v * b[tag] for tag, v in a.items() if tag in b)


def _norm(vec: dict[str, float]) -> float:
    return math.sqrt(sum(v * v for v in vec.values()))


def _unit_vector(vec: dict[str, float]) -> dict[str, float]:
    norm = _norm(vec)
    return {tag: v / norm for tag, v in vec.items() if v != 0} if norm else {}


def cosine(a: dict[str, float], b: dict[str, float]) -> float:
    """cosine of two sparse vectors, dot / (|a| * |b|). 0 if either is empty."""
    norms = _norm(a) * _norm(b)
    return _dot(a, b) / norms if norms else 0.0


def build_user_vector(
    plays: dict[str, float],
    artist_vectors: dict[str, dict[str, float]],
    *,
    loved_counts: dict[str, int] | None = None,
    blocked: set[str] | None = None,
    include_loved_only: bool = False,
) -> dict[str, float]:
    """sum log-scaled played artists into one taste vector, skipping blocked
    artists and modestly boosting artists with loved tracks."""
    blocked_keys = {name.lower() for name in blocked or ()}
    loved = {
        a.lower(): count for a, count in (loved_counts or {}).items()
        if count > 0 and a.lower() not in blocked_keys
    }

    weights: dict[str, float] = defaultdict(float)
    for artist, play_score in plays.items():
        key = artist.lower()
        if play_score > 0 and key not in blocked_keys:
            boost = min(LOVED_BOOST_CAP, LOVED_BOOST_SCALE * math.log1p(loved.get(key, 0)))
            weights[key] += math.log1p(play_score) * (1.0 + boost)
    if include_loved_only:
        for key, count in loved.items():
            if key not in weights:
                weights[key] = LOVED_ONLY_WEIGHT * math.log1p(count)

    vectors = {a.lower(): vec for a, vec in artist_vectors.items()}
    taste: dict[str, float] = defaultdict(float)
    for key, weight in weights.items():
        for tag, value in vectors.get(key, {}).items():
            taste[tag] += weight * value
    return dict(taste)


def build_seed_profile(
    seeds: list[str],
    artist_vectors: dict[str, dict[str, float]],
    artist_similars: dict[str, list[str]] | None = None,
    blocked: set[str] | None = None,
) -> tuple[dict[str, float], dict[str, tuple[str, float]]]:
    """build (seed_vector, direct_seed_matches) for typed seeds.

    tagged seeds contribute their own unit vector. seeds lacking usable tags
    fall back to cached artist_similars: tagged non-blocked similars build a
    backup unit vector, and every non-blocked similar gets a position score
    scaled by 1/sqrt(effective_seeds) so direct matches rank even if unrelated.
    """
    blocked_keys = {name.lower() for name in blocked or ()}
    by_key = {a.lower(): (a, vec) for a, vec in artist_vectors.items()}
    similars = artist_similars or {}

    seed_vec: dict[str, float] = defaultdict(float)
    direct_raw: dict[str, float] = defaultdict(float)
    direct_display: dict[str, str] = {}
    effective = 0

    for seed in seeds:
        key = seed.lower()
        if key in blocked_keys:
            continue
        entry = by_key.get(key)
        unit = _unit_vector(entry[1]) if entry else {}
        if unit:
            for tag, val in unit.items():
                seed_vec[tag] += val
            effective += 1
            continue

        sims = [
            s for s in similars.get(key, ())
            if s.lower() != key and s.lower() not in blocked_keys
        ]
        if not sims:
            continue
        effective += 1
        backup: dict[str, float] = defaultdict(float)
        for idx, sim_name in enumerate(sims):
            skey = sim_name.lower()
            rank_score = 1.0 / (1.0 + SIMILAR_RANK_DECAY * idx)
            direct_raw[skey] += rank_score
            sim_entry = by_key.get(skey)
            direct_display.setdefault(skey, sim_entry[0] if sim_entry else sim_name)
            if sim_entry:
                for tag, val in _unit_vector(sim_entry[1]).items():
                    backup[tag] += rank_score * val
        for tag, val in _unit_vector(backup).items():
            seed_vec[tag] += val

    scale = 1.0 / math.sqrt(effective) if effective else 0.0
    direct = {
        key: (direct_display[key], min(1.0, raw * scale))
        for key, raw in direct_raw.items()
    }
    return dict(seed_vec), direct


def recommend(
    user_vector: dict[str, float],
    artist_vectors: dict[str, dict[str, float]],
    already_played: set[str],
    k: int = 20,
    seed_vector: dict[str, float] | None = None,
    recent_vector: dict[str, float] | None = None,
    direct_seed_matches: dict[str, tuple[str, float]] | None = None,
) -> list[tuple[str, float]]:
    """top k unplayed artists as (artist, score), best first.

    blends recent and lifetime tag similarity when recent_vector is present,
    applies SEED_WEIGHT for seed_vector/direct_seed_matches, then reranks a
    bounded shortlist with a deterministic soft penalty while reporting the
    unpenalized 0-1 match score.
    """
    excluded = {name.lower() for name in already_played}
    life_unit, rec_unit, seed_unit = (
        _unit_vector(vec or {}) for vec in (user_vector, recent_vector, seed_vector)
    )
    direct = {key.lower(): v for key, v in (direct_seed_matches or {}).items() if v[1] > 0}
    has_seed = bool(seed_unit or direct)

    scored: list[tuple[str, float, dict[str, float]]] = []
    for artist, vec in artist_vectors.items():
        key = artist.lower()
        if key in excluded:
            continue
        life, rec, seed = _dot(life_unit, vec), _dot(rec_unit, vec), _dot(seed_unit, vec)
        # whatever is left in `direct` afterwards has no tags of its own
        direct_score = direct.pop(key)[1] if key in direct else 0.0
        if not (life or rec or seed or direct_score):
            continue
        norm = _norm(vec) or 1.0
        score = life / norm or rec / norm
        if life_unit and rec_unit:
            score = RECENT_WEIGHT * (rec / norm) + (1.0 - RECENT_WEIGHT) * (life / norm)
        if has_seed:
            score = (1.0 - SEED_WEIGHT) * score + SEED_WEIGHT * max(seed / norm, direct_score)
        if score > 0:
            scored.append((artist, score, vec))
    scored += [
        (display, SEED_WEIGHT * score, {})
        for key, (display, score) in direct.items() if key not in excluded
    ]

    scored.sort(key=lambda item: (-item[1], item[0].lower(), item[0]))
    shortlist = scored[: max(k * DIVERSITY_SHORTLIST_FACTOR, DIVERSITY_SHORTLIST_MIN)]
    pool = [(artist, score, _unit_vector(vec)) for artist, score, vec in shortlist]
    redundancy = [0.0] * len(pool)  # how much each repeats what is already picked
    left = set(range(len(pool)))

    def rank(i: int) -> tuple:
        artist, score, _ = pool[i]
        return -score / (1.0 + DIVERSITY_PENALTY * redundancy[i]), -score, artist.lower(), artist

    picked: list[tuple[str, float]] = []
    while left and len(picked) < k:
        best = min(left, key=rank)
        left.remove(best)
        artist, score, unit = pool[best]
        picked.append((artist, score))
        for i in left:
            redundancy[i] += _dot(unit, pool[i][2])
    return picked
