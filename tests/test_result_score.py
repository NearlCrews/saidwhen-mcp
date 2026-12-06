"""``search._result_score`` — a raw search hit → 0..1 relevance string."""

from saidwhen import search

# --- vector hits: cosine ``_distance`` -> 1 - d/2 ---


def test_zero_distance_max_score():
    assert search._result_score({"_distance": 0.0}) == "1.000"


def test_distance_two_min_score():
    assert search._result_score({"_distance": 2.0}) == "0.000"


def test_distance_above_two_clamped_to_zero():
    assert search._result_score({"_distance": 5.0}) == "0.000"


def test_distance_one_midpoint():
    assert search._result_score({"_distance": 1.0}) == "0.500"


def test_returns_three_decimals():
    s = search._result_score({"_distance": 0.5})
    assert s.count(".") == 1
    assert len(s.split(".")[1]) == 3


# --- hybrid hits: default RRF ``_relevance_score`` -> normalized score ---


def test_relevance_score_zero_is_zero():
    assert search._result_score({"_relevance_score": 0.0}) == "0.000"


def test_top_rank_in_both_result_lists_is_one():
    assert search._result_score({"_relevance_score": 2 / (search._RRF_K + 1)}) == "1.000"


def test_top_rank_in_one_result_list_is_half():
    assert search._result_score({"_relevance_score": 1 / (search._RRF_K + 1)}) == "0.500"


def test_relevance_score_is_clamped():
    assert search._result_score({"_relevance_score": -1.0}) == "0.000"
    assert search._result_score({"_relevance_score": 1.0}) == "1.000"


def test_relevance_score_preferred_over_distance():
    # A hybrid hit can carry both; ``_relevance_score`` wins.
    assert search._result_score({"_relevance_score": 0.0, "_distance": 0.0}) == "0.000"


# --- FTS hits: non-negative raw score -> monotonic bounded score ---


def test_fts_score_is_bounded_and_nonempty():
    assert search._result_score({"_score": 0.0}) == "0.000"
    assert search._result_score({"_score": 1.0}) == "0.500"
    assert search._result_score({"_score": 9.0}) == "0.900"


def test_fts_score_preferred_over_distance():
    assert search._result_score({"_score": 1.0, "_distance": 0.0}) == "0.500"


def test_negative_fts_score_is_clamped():
    assert search._result_score({"_score": -1.0}) == "0.000"


# --- degenerate inputs ---


def test_missing_both_returns_empty():
    assert search._result_score({}) == ""


def test_non_finite_returns_empty():
    assert search._result_score({"_distance": float("nan")}) == ""
    assert search._result_score({"_relevance_score": float("inf")}) == ""
    assert search._result_score({"_score": float("nan")}) == ""
