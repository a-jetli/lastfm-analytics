import math

import pytest

from app import recommender


@pytest.mark.parametrize("name", ["Radiohead", "RADIOHEAD", "radiohead"])
def test_taste_and_seed_vectors_match_artist_casing(name):
    vectors = {"Radiohead": {"rock": 0.75, "electronic": 0.25}}
    taste = recommender.build_user_vector({name: 5, "Unknown": 100}, vectors)
    seed = recommender.build_user_vector({name: 1}, vectors)
    assert taste == pytest.approx({"rock": 0.75 * math.log(6), "electronic": 0.25 * math.log(6)})
    assert seed == pytest.approx({"rock": 0.75 * math.log(2), "electronic": 0.25 * math.log(2)})


def test_blends_recent_and_lifetime_similarities_and_falls_back_when_recent_empty():
    vectors = {
        "Both": {"rock": 1.0, "jazz": 1.0},
        "RecentOnly": {"jazz": 1.0},
        "LifetimeOnly": {"rock": 1.0},
    }
    lifetime = {"rock": 1.0}
    recent = {"jazz": 1.0}

    blended = dict(recommender.recommend(lifetime, vectors, set(), recent_vector=recent))
    assert blended["Both"] == pytest.approx(math.sqrt(0.5))
    assert blended["LifetimeOnly"] == pytest.approx(1.0 - recommender.RECENT_WEIGHT)
    assert blended["RecentOnly"] == pytest.approx(recommender.RECENT_WEIGHT)

    lifetime_only = dict(recommender.recommend(lifetime, vectors, set(), recent_vector={}))
    assert lifetime_only["LifetimeOnly"] == pytest.approx(1.0)
    assert "RecentOnly" not in lifetime_only


def test_loved_boost_is_modest_and_blocked_artists_do_not_steer_taste():
    vectors = {
        "Unloved": {"rock": 1.0},
        "Loved": {"jazz": 1.0},
        "Heavy": {"folk": 1.0},
        "Blocked": {"metal": 1.0},
        "LovedOnly": {"ambient": 1.0},
    }
    taste = recommender.build_user_vector(
        {"Unloved": 10, "Loved": 10, "Heavy": 200, "Blocked": 500},
        vectors,
        loved_counts={"loved": 2, "Blocked": 10, "LovedOnly": 3},
        blocked={"blocked"},
        include_loved_only=True,
    )
    assert "metal" not in taste
    assert taste["jazz"] > taste["rock"]
    assert taste["folk"] > taste["jazz"]
    assert taste["ambient"] == pytest.approx(recommender.LOVED_ONLY_WEIGHT * math.log1p(3))

    recent = recommender.build_user_vector(
        {"Unloved": 10}, vectors, loved_counts={"LovedOnly": 3}, include_loved_only=False
    )
    assert "ambient" not in recent


def test_seed_profile_uses_similars_only_for_untagged_seeds_and_ranks_direct_matches():
    vectors = {
        "UserFav": {"rock": 1.0},
        "RockCand": {"rock": 1.0},
        "TaggedSeed": {"jazz": 1.0},
        "JazzCand": {"jazz": 1.0},
        "IgnoredSim": {"metal": 1.0},
        "BlockedSim": {"punk": 1.0},
        "SimTagged": {"shoegaze": 1.0},
        "BackupHit": {"shoegaze": 1.0},
        "SimUnrelated": {"polka": 1.0},
    }
    similars = {
        "taggedseed": ["IgnoredSim"],
        "untaggedseed": ["BlockedSim", "SimTagged", "SimUnrelated", "SimUntagged"],
    }

    # Tagged seed ignores artist_similars completely.
    svec, direct = recommender.build_seed_profile(["TaggedSeed"], vectors, similars)
    assert direct == {}
    assert set(svec) == {"jazz"}

    # Untagged seed skips blocked similars, builds backup tag vector, and ranks direct matches.
    svec, direct = recommender.build_seed_profile(
        ["UntaggedSeed"], vectors, similars, blocked={"blockedsim"}
    )
    assert "punk" not in svec
    assert "shoegaze" in svec
    assert "blockedsim" not in direct
    assert set(direct) == {"simtagged", "simunrelated", "simuntagged"}

    ranked = recommender.recommend(
        {"rock": 1.0},
        vectors,
        {"UserFav", "UntaggedSeed", "BlockedSim", "TaggedSeed", "IgnoredSim"},
        k=10,
        seed_vector=svec,
        direct_seed_matches=direct,
    )
    by_name = dict(ranked)
    assert "SimUntagged" in by_name
    assert "SimUnrelated" in by_name
    assert "BackupHit" in by_name
    assert by_name["SimUntagged"] == pytest.approx(
        recommender.SEED_WEIGHT / (1.0 + 2 * recommender.SIMILAR_RANK_DECAY)
    )


def test_diversity_soft_penalty_is_deterministic_and_keeps_reported_scores_meaningful():
    vectors = {f"Rock{i:02d}": {"rock": 1.0} for i in range(6)}
    vectors.update({f"Jazz{i:02d}": {"jazz": 1.0} for i in range(3)})
    vectors["WeakFolk"] = {"folk": 1.0}
    taste = {"rock": 0.85, "jazz": 0.55, "folk": 0.05}

    r1 = recommender.recommend(taste, vectors, set(), k=6)
    reversed_vectors = dict(reversed(list(vectors.items())))
    r2 = recommender.recommend(taste, reversed_vectors, set(), k=6)

    assert r1 == r2
    names = [name for name, _ in r1]
    assert "Jazz00" in names[:4]
    assert "WeakFolk" not in names
    # Reported score stays the unpenalized cosine even after diversity reordering.
    scores = dict(r1)
    assert scores["Rock00"] == pytest.approx(recommender.cosine(taste, {"rock": 1.0}))
    assert scores["Rock03"] == pytest.approx(recommender.cosine(taste, {"rock": 1.0}))
    assert scores["Jazz00"] == pytest.approx(recommender.cosine(taste, {"jazz": 1.0}))
