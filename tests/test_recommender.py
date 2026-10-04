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
