"""The slashing invariants that test_slash.py checks at each epoch boundary."""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "integration-tests"))

from test.infra.slashing import (  # noqa: E402
    classify_reissues,
    epoch_boundaries,
    moved_once,
    rejected_slash_carriers,
    zero_stake_members,
)

BOND = 100


def failure(series, bond=BOND) -> str:
    result = moved_once(series, bond)
    assert result is not None, f"{series} passed"
    return result


@pytest.mark.parametrize(
    ("low", "high", "length", "expected"),
    [
        (13, 35, 10, [20, 30]),
        (20, 30, 10, [30]),
        (19, 20, 10, [20]),
        (21, 29, 10, []),
        (0, 9, 4, [4, 8]),
    ],
)
def test_epoch_boundaries(low, high, length, expected):
    assert epoch_boundaries(low, high, length) == expected


def test_epoch_boundaries_need_a_positive_length():
    with pytest.raises(AssertionError):
        epoch_boundaries(0, 10, 0)


def test_zero_stake_members():
    assert zero_stake_members({"b": 0, "a": 200, "c": 0}) == ["b", "c"]
    assert zero_stake_members({"a": 200}) == []


def test_one_move_holds():
    series = [(10, BOND, 0), (11, BOND, 0), (12, 0, BOND), (13, 0, BOND)]
    assert moved_once(series, BOND) is None


def test_a_reissued_slash_that_moves_nothing_holds():
    series = [(10, BOND, 5), (11, 0, BOND + 5), (12, 0, BOND + 5), (13, 0, BOND + 5)]
    assert moved_once(series, BOND) is None


def test_a_second_move_fails():
    series = [(10, BOND, 0), (11, 0, BOND), (12, BOND, BOND), (13, 0, 2 * BOND)]
    assert "at #12" in failure(series)


def test_a_coop_rise_without_the_bond_fails():
    series = [(10, BOND, 0), (11, BOND, BOND), (12, 0, 2 * BOND)]
    assert "at #11" in failure(series)


def test_a_drop_without_the_coop_rise_fails():
    series = [(10, BOND, 0), (11, 0, 0)]
    assert "at #11" in failure(series)


def test_a_stake_that_stays_fails():
    series = [(10, BOND, 0), (11, BOND, 0)]
    assert "not 0" in failure(series)


def test_a_series_that_starts_after_the_slash_fails():
    series = [(10, 0, BOND), (11, 0, BOND)]
    assert "not the bond" in failure(series)


def test_one_block_is_not_enough():
    assert "needs a block before it" in failure([(10, 0, BOND)])


def test_no_bond_fails():
    assert "no stake" in failure([(10, 0, 0), (11, 0, 0)], 0)


A = "aa" * 32
B = "bb" * 32
C = "cc" * 32
D = "dd" * 32


def test_merge_rejections_are_read_from_the_log():
    lines = [
        "INFO casper: DagMerger rejected 2 slashes: aaaaaaaaaaaaaaaa, bbbbbbbbbbbbbbbb",
        "2026-12-02T23:00:01Z DEBUG casper: DagMerger.merge: base=00, rejected_slash=0",
        "2026-12-02T23:00:02Z INFO casper: DagMerger rejected 1 slashes: cccccccccccccccc",
    ]
    assert rejected_slash_carriers(lines) == [
        "aaaaaaaaaaaaaaaa",
        "bbbbbbbbbbbbbbbb",
        "cccccccccccccccc",
    ]


def test_a_log_without_merge_rejections_has_none():
    assert rejected_slash_carriers(["INFO casper: block added", ""]) == []


def test_a_count_that_does_not_match_the_list_fails():
    with pytest.raises(AssertionError):
        rejected_slash_carriers(["DagMerger rejected 3 slashes: aaaaaaaaaaaaaaaa"])


def test_slashes_without_a_slashing_ancestor_are_not_reissues():
    result = classify_reissues([(A, None), (B, None)], [])
    assert (result.total, result.on_ancestor, result.rejected) == (2, 0, [])


def test_a_slash_on_a_rejected_ancestor_is_a_reissue_after_a_merge_rejection():
    result = classify_reissues([(A, None), (B, A)], [A[:16]])
    assert result.rejected == [A[:10]]
    assert result.after_rejection == [B[:10]]
    assert result.duplicates == []
    assert result.on_ancestor == 1


def test_a_slash_on_an_ancestor_that_took_effect_is_a_duplicate():
    result = classify_reissues([(A, None), (C, A), (D, B)], [B[:16]])
    assert result.after_rejection == [D[:10]]
    assert result.duplicates == [C[:10]]
    assert result.on_ancestor == 2


def test_the_summary_names_each_class():
    summary = classify_reissues([(A, None), (B, A)], [A[:16]]).summary()
    assert "1 rejected by a merge" in summary
    assert "1 on a slashing ancestor" in summary
    assert B[:10] in summary
