"""The slashing invariants that test_slash.py checks at each epoch boundary."""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "integration-tests"))

from test.infra.slashing import (  # noqa: E402
    MergeRejection,
    Reissue,
    assert_reissues_allowed,
    classify_reissues,
    epoch_boundaries,
    merge_rejections,
    moved_once,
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
E = "ee" * 32


def test_merge_rejections_are_read_from_the_log():
    lines = [
        "INFO casper: DagMerger rejected 2 slashes: aaaaaaaaaaaaaaaa, bbbbbbbbbbbbbbbb",
        "DEBUG casper: DagMerger.merge: base=00, rejected_slash=0",
        "INFO casper: DagMerger rejected 1 slashes: cccccccccccccccc",
    ]
    assert merge_rejections(lines) == [
        MergeRejection(carriers=("aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb")),
        MergeRejection(carriers=("cccccccccccccccc",)),
    ]


def test_merge_rejections_with_parents_are_read_from_the_log():
    line = (
        "INFO casper: DagMerger rejected 1 slashes (parents [cccccccccccccccc, "
        "dddddddddddddddd], base 0000000000000000): aaaaaaaaaaaaaaaa"
    )
    assert merge_rejections([line]) == [
        MergeRejection(
            carriers=("aaaaaaaaaaaaaaaa",),
            parents=("cccccccccccccccc", "dddddddddddddddd"),
            base="0000000000000000",
        )
    ]


def test_a_log_without_merge_rejections_has_none():
    assert merge_rejections(["INFO casper: block added", ""]) == []


def test_a_count_that_does_not_match_the_list_fails():
    with pytest.raises(AssertionError):
        merge_rejections(["DagMerger rejected 3 slashes: aaaaaaaaaaaaaaaa"])


def _rejection(*carriers, parents=None):
    """A log line that rejects the slashes of ``carriers`` in a merge of
    ``parents`` (block order, the first is the base)."""
    return MergeRejection(
        carriers=tuple(c[:16] for c in carriers),
        parents=None if parents is None else tuple(p[:16] for p in parents),
        base=None if parents is None else parents[0][:16],
    )


def _reissue(ancestors, parents, in_base=(), base_stake=BOND, block_hash=B):
    return Reissue(
        block_hash=block_hash,
        parents=tuple(parents),
        ancestors=frozenset(ancestors),
        in_base=frozenset(in_base),
        base_stake=base_stake,
    )


def test_slashes_without_a_slashing_ancestor_are_not_reissues():
    result = classify_reissues([A, B], [], [])
    assert (result.total, result.on_ancestor, result.rejected) == (2, 0, [])


def test_a_slash_on_an_ancestor_that_no_merge_rejected_is_a_duplicate():
    result = classify_reissues([A, B], [_reissue([A], [C, D])], [_rejection(C)])
    assert result.duplicates == [B[:10]]
    assert result.on_ancestor == 1


def test_no_stake_in_the_main_parent_is_a_duplicate():
    reissue = _reissue([A], [C, D], in_base=[A], base_stake=0)
    result = classify_reissues([A, B], [reissue], [_rejection(A, parents=[C, D])])
    assert result.duplicates == [B[:10]]


def test_without_parents_in_the_log_a_rejected_ancestor_is_unknown():
    result = classify_reissues([A, B], [_reissue([A], [D, C])], [_rejection(A)])
    assert result.rejected == [A[:10]]
    assert result.unknown == [B[:10]]


def test_a_rejection_by_the_blocks_own_merge_is_after_a_merge_rejection():
    result = classify_reissues([A, B], [_reissue([A], [D, C])], [_rejection(A, parents=[D, C])])
    assert result.after_rejection == [B[:10]]
    assert result.on_ancestor == 1


def test_a_merge_of_the_same_parents_in_another_order_does_not_explain_a_reissue():
    result = classify_reissues([A, B], [_reissue([A], [D, C])], [_rejection(A, parents=[C, D])])
    assert result.unknown == [B[:10]]


def test_a_line_with_the_same_parents_and_another_base_does_not_explain_a_reissue():
    line = MergeRejection(carriers=(A[:16],), parents=(D[:16], C[:16]), base=C[:16])
    result = classify_reissues([A, B], [_reissue([A], [D, C])], [line])
    assert result.unknown == [B[:10]]


def test_a_merge_of_other_parents_does_not_explain_a_reissue():
    result = classify_reissues([A, B], [_reissue([A], [C, D])], [_rejection(A, parents=[C, A])])
    assert result.unknown == [B[:10]]
    assert result.duplicates == []


def test_an_earlier_rejection_and_another_parent_set_is_unknown_not_a_duplicate():
    result = classify_reissues(
        [A, B],
        [_reissue([A], [C, D, E])],
        [_rejection(A, parents=[A, C]), _rejection(C, parents=[D, E])],
    )
    assert result.unknown == [B[:10]]
    assert result.duplicates == []


def test_each_merged_slashing_ancestor_must_be_rejected_by_the_blocks_merge():
    result = classify_reissues(
        [A, C, B],
        [_reissue([A, C], [D, E])],
        [_rejection(A, parents=[D, E]), _rejection(C, parents=[A, D])],
    )
    assert result.unknown == [B[:10]]


def test_a_merged_slash_that_no_merge_rejected_is_a_duplicate_with_a_rejected_one():
    result = classify_reissues(
        [A, C, B], [_reissue([A, C], [D, E])], [_rejection(A, parents=[D, E])]
    )
    assert result.duplicates == [B[:10]]


def test_an_ancestor_in_the_main_parents_lineage_needs_stake_in_the_main_parent():
    reissue = _reissue([A, C], [D, E], in_base=[C])
    result = classify_reissues([A, C, B], [reissue], [_rejection(A, parents=[D, E])])
    assert result.after_rejection == [B[:10]]


def test_the_summary_names_each_class():
    summary = classify_reissues([A, B], [_reissue([A], [A])], [_rejection(A)]).summary()
    assert "1 rejected by a merge" in summary
    assert "0 after a merge rejection" in summary
    assert "1 unknown" in summary


FIRST_SLASH = "c646304aa2c819d7" + "0" * 48
REISSUE = "40f379314efee522" + "0" * 48
REISSUE_PARENTS = [
    "a6d1e9936fda2c08" + "0" * 48,
    "02cdaa85a8d70db9" + "0" * 48,
    "f30f144c40809011" + "0" * 48,
]
RUN_47031955058_LOG = [
    "DagMerger rejected 2 slashes (parents [22ad721211de4cb1, c646304aa2c819d7, "
    "fbe54e5d7038a939], base 22ad721211de4cb1): c646304aa2c819d7, fbe54e5d7038a939",
    "DagMerger rejected 1 slashes (parents [a6d1e9936fda2c08, 02cdaa85a8d70db9, "
    "f30f144c40809011], base a6d1e9936fda2c08): c646304aa2c819d7",
    "DagMerger rejected 1 slashes (parents [0df7274358daa5da, 40d5bd7689724c88, "
    "40f379314efee522], base 0df7274358daa5da): 40f379314efee522",
]


def _run_47031955058(parents=REISSUE_PARENTS, log=RUN_47031955058_LOG, base_stake=BOND):
    reissue = _reissue([FIRST_SLASH], parents, base_stake=base_stake, block_hash=REISSUE)
    return classify_reissues([FIRST_SLASH, REISSUE], [reissue], merge_rejections(log))


def test_a_reissue_after_a_merge_rejection_passes():
    classified = _run_47031955058()
    assert classified.after_rejection == [REISSUE[:10]]
    assert_reissues_allowed(classified, "validator1")


def test_a_reissue_after_the_slash_took_effect_fails():
    classified = _run_47031955058(log=[])
    assert classified.duplicates == [REISSUE[:10]]
    with pytest.raises(AssertionError, match="after the slash took effect.*40f379314e"):
        assert_reissues_allowed(classified, "validator1")


def test_a_reissue_on_a_main_parent_without_stake_fails():
    classified = _run_47031955058(base_stake=0)
    with pytest.raises(AssertionError, match="after the slash took effect.*40f379314e"):
        assert_reissues_allowed(classified, "validator1")


def test_a_reissue_that_the_log_cannot_explain_fails():
    other_parents = REISSUE_PARENTS[:2] + ["0df7274358daa5da" + "0" * 48]
    classified = _run_47031955058(parents=other_parents)
    assert classified.unknown == [REISSUE[:10]]
    with pytest.raises(AssertionError, match="no logged merge rejection.*40f379314e"):
        assert_reissues_allowed(classified, "validator1")


def test_a_reissue_whose_parents_are_in_another_order_fails():
    reordered = [REISSUE_PARENTS[1], REISSUE_PARENTS[0], REISSUE_PARENTS[2]]
    with pytest.raises(AssertionError, match="no logged merge rejection"):
        assert_reissues_allowed(_run_47031955058(parents=reordered), "validator1")


def test_slashes_without_a_slashing_ancestor_pass():
    assert_reissues_allowed(classify_reissues([FIRST_SLASH], [], []), "validator1")
