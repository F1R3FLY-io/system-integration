"""The slashing invariants that test_slash.py checks at each epoch boundary."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "integration-tests"))

from test.infra.slashing import (  # noqa: E402
    MergeRejection,
    assert_reissues_allowed,
    block_dependencies,
    classify_reissues,
    epoch_boundaries,
    latest_by_sender,
    merge_rejections,
    moved_once,
    pre_state_stake,
    read_limit,
    record_pre_state_stakes,
    rejected_slashes,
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
            parents=frozenset({"cccccccccccccccc", "dddddddddddddddd"}),
        )
    ]


def test_a_log_without_merge_rejections_has_none():
    assert merge_rejections(["INFO casper: block added", ""]) == []


def test_a_count_that_does_not_match_the_list_fails():
    with pytest.raises(AssertionError):
        merge_rejections(["DagMerger rejected 3 slashes: aaaaaaaaaaaaaaaa"])


def _rejection(carrier, parents=None):
    return MergeRejection(
        carriers=(carrier[:16],),
        parents=None if parents is None else frozenset(p[:16] for p in parents),
    )


def test_slashes_without_a_slashing_ancestor_are_not_reissues():
    result = classify_reissues([(A, ()), (B, ())], {}, [])
    assert (result.total, result.on_ancestor, result.rejected) == (2, 0, [])


def test_a_slash_on_an_ancestor_that_no_merge_rejected_is_a_duplicate():
    result = classify_reissues([(A, ()), (B, (A,))], {B: [A]}, [_rejection(C)])
    assert result.no_rejection_logged == [B[:10]]
    assert result.on_ancestor == 1


def test_without_parents_in_the_log_a_rejected_ancestor_is_unknown():
    result = classify_reissues([(A, ()), (B, (A,))], {B: [A, C]}, [_rejection(A)])
    assert result.rejected == [A[:10]]
    assert result.unknown == [B[:10]]


def test_a_rejection_by_the_merge_of_the_blocks_parents_is_after_a_merge_rejection():
    result = classify_reissues([(A, ()), (B, (A,))], {B: [D, C]}, [_rejection(A, [C, D])])
    assert result.after_rejection == [B[:10]]
    assert result.on_ancestor == 1


def test_a_merge_of_other_parents_does_not_explain_a_reissue():
    result = classify_reissues([(A, ()), (B, (A,))], {B: [C, D]}, [_rejection(A, [C, A])])
    assert result.unknown == [B[:10]]
    assert result.no_rejection_logged == []


def test_an_earlier_rejection_and_another_parent_set_is_unknown_not_a_duplicate():
    result = classify_reissues(
        [(A, ()), (B, (A,))],
        {B: [C, D, E]},
        [_rejection(A, [A, C]), _rejection(C, [D, E])],
    )
    assert result.unknown == [B[:10]]
    assert result.no_rejection_logged == []


def test_a_block_with_one_parent_stays_unknown():
    result = classify_reissues([(A, ()), (B, (A,))], {B: [C]}, [_rejection(A, [C, D])])
    assert result.unknown == [B[:10]]


def test_the_summary_names_each_class():
    summary = classify_reissues([(A, ()), (B, (A,))], {B: [A]}, [_rejection(A)]).summary()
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


def _run_47031955058(parents=REISSUE_PARENTS, log=RUN_47031955058_LOG):
    return classify_reissues(
        [(FIRST_SLASH, ()), (REISSUE, (FIRST_SLASH,))],
        {REISSUE: parents},
        merge_rejections(log),
    )


def test_the_run_47031955058_reissue_is_after_a_merge_rejection_in_the_report():
    assert _run_47031955058().after_rejection == [REISSUE[:10]]


ON_FIRST_SLASH = {REISSUE: (FIRST_SLASH,)}
RUN_REJECTED = rejected_slashes(merge_rejections(RUN_47031955058_LOG))


def test_the_run_47031955058_reissue_passes():
    assert_reissues_allowed({REISSUE: BOND}, ON_FIRST_SLASH, RUN_REJECTED, [], "validator1")


def test_a_reissue_without_stake_in_its_pre_state_fails():
    with pytest.raises(AssertionError, match="no stake in the pre-state of.*40f379314e"):
        assert_reissues_allowed({REISSUE: 0}, ON_FIRST_SLASH, RUN_REJECTED, [], "validator1")


def test_a_reissue_whose_pre_state_could_not_be_read_fails():
    with pytest.raises(AssertionError, match="could not be read.*40f379314e: block not found"):
        assert_reissues_allowed(
            {REISSUE: "block not found"}, ON_FIRST_SLASH, RUN_REJECTED, [], "validator1"
        )


def test_a_reissue_whose_pre_state_was_not_read_fails():
    with pytest.raises(AssertionError, match="was not read for.*40f379314e"):
        assert_reissues_allowed({}, ON_FIRST_SLASH, RUN_REJECTED, [], "validator1")


def test_a_reissue_with_stake_and_no_merge_rejection_fails():
    with pytest.raises(
        AssertionError, match="reissue without a merge rejection.*40f379314e on c646304aa2"
    ):
        assert_reissues_allowed({REISSUE: BOND}, ON_FIRST_SLASH, frozenset(), [], "validator1")


def test_a_rejection_of_only_one_of_two_ancestors_fails():
    with pytest.raises(AssertionError, match="without a merge rejection.*40f379314e on bbbbbbbbbb"):
        assert_reissues_allowed(
            {REISSUE: BOND}, {REISSUE: (FIRST_SLASH, B)}, RUN_REJECTED, [], "validator1"
        )


def test_a_rejection_on_any_node_with_any_parents_is_sufficient():
    rejected = rejected_slashes(merge_rejections(RUN_47031955058_LOG[:1]))
    assert_reissues_allowed({REISSUE: BOND}, ON_FIRST_SLASH, rejected, [], "validator1")


def test_an_unread_log_and_no_rejection_fails_with_the_log_error():
    with pytest.raises(AssertionError, match="logs of .*validator2: OSError.* could not be read"):
        assert_reissues_allowed(
            {REISSUE: BOND}, ON_FIRST_SLASH, frozenset(), ["validator2: OSError: gone"], "v1"
        )


def test_an_unread_log_does_not_fail_when_another_log_has_the_rejection():
    assert_reissues_allowed(
        {REISSUE: BOND}, ON_FIRST_SLASH, RUN_REJECTED, ["validator2: OSError: gone"], "v1"
    )


def test_slashes_without_a_reissue_pass_even_with_unread_logs():
    assert_reissues_allowed({}, {}, frozenset(), ["validator2: OSError: gone"], "validator1")


class _Client:
    def __init__(self, bonds, withdrawers=None):
        self.answers = {"getBonds": bonds, "getWithdrawers": withdrawers or {}}
        self.calls = []

    def exploratory_deploy(self, term, block_hash, **options):
        method = "getWithdrawers" if "getWithdrawers" in term else "getBonds"
        self.calls.append((method, block_hash, options.get("usePreStateHash", False)))
        answer = self.answers[method]
        if isinstance(answer, Exception):
            raise answer
        return [answer]


@pytest.fixture
def _plain_maps(monkeypatch):
    monkeypatch.setattr("f1r3fly.par.par_as_map", lambda par: par)


def test_the_pre_state_stake_is_read_on_the_blocks_pre_state(_plain_maps):
    client = _Client({"aa11": "100", "bb22": "0"})
    assert pre_state_stake(client, "aa11", REISSUE) == 100
    assert client.calls == [("getBonds", REISSUE, True), ("getWithdrawers", REISSUE, True)]


def test_the_pre_state_stake_adds_the_stake_in_quarantine(_plain_maps):
    client = _Client({"aa11": "0"}, {"aa11": [70, 1234], "bb22": [5, 99]})
    assert pre_state_stake(client, "aa11", REISSUE) == 70
    assert pre_state_stake(_Client({"aa11": "30"}, {"aa11": [70, 1234]}), "aa11", REISSUE) == 100


def test_an_offender_missing_from_the_pre_state_has_no_stake(_plain_maps):
    assert pre_state_stake(_Client({"bb22": "100"}, {"bb22": [5, 99]}), "aa11", REISSUE) == 0


def test_a_failed_pre_state_read_gives_its_error():
    stake = pre_state_stake(_Client(RuntimeError("block not found")), "aa11", REISSUE)
    assert stake == "RuntimeError: block not found"


def test_a_failed_withdrawers_read_gives_its_error(_plain_maps):
    stake = pre_state_stake(_Client({"aa11": "100"}, RuntimeError("busy")), "aa11", REISSUE)
    assert stake == "RuntimeError: busy"


class _Flaky:
    def __init__(self, answers):
        self.answers = list(answers)
        self.read = []

    def exploratory_deploy(self, term, block_hash, **options):
        self.read.append(block_hash)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return [answer]


def test_a_failed_pre_state_read_is_read_again(monkeypatch):
    monkeypatch.setattr("f1r3fly.par.par_as_map", lambda par: par)
    client = _Flaky([RuntimeError("deadline exceeded"), {"aa11": "100"}, {}])
    stakes = {}
    record_pre_state_stakes(client, "aa11", [(REISSUE, (FIRST_SLASH,))], stakes)
    assert stakes == {REISSUE: "RuntimeError: deadline exceeded"}
    record_pre_state_stakes(client, "aa11", [(REISSUE, (FIRST_SLASH,))], stakes)
    assert stakes == {REISSUE: 100}


def test_a_pre_state_stake_that_was_read_is_kept(monkeypatch):
    monkeypatch.setattr("f1r3fly.par.par_as_map", lambda par: par)
    client = _Flaky([])
    stakes = {REISSUE: 100}
    record_pre_state_stakes(client, "aa11", [(REISSUE, (FIRST_SLASH,))], stakes)
    assert stakes == {REISSUE: 100} and client.read == []


def test_a_block_without_a_slashing_ancestor_gets_no_pre_state_read():
    client = _Flaky([])
    stakes = {}
    record_pre_state_stakes(client, "aa11", [(FIRST_SLASH, ())], stakes)
    assert stakes == {} and client.read == []


def test_the_summary_does_not_say_that_an_unlogged_slash_took_effect():
    summary = classify_reissues([(FIRST_SLASH, ()), (REISSUE, (FIRST_SLASH,))], {}, []).summary()
    assert "with no rejection logged ['40f379314e']" in summary
    assert "took effect" not in summary


def _block(name: str, number: int, parents=(), justified=()):
    return SimpleNamespace(
        blockHash=name.encode(),
        header=SimpleNamespace(parentsHashList=[p.encode() for p in parents]),
        justifications=[SimpleNamespace(latestBlockHash=j.encode()) for j in justified],
        body=SimpleNamespace(state=SimpleNamespace(blockNumber=number)),
    )


def _dag(*blocks):
    by_hex = {b.blockHash.hex(): b for b in blocks}
    fetched = []

    def fetch(block_hash):
        fetched.append(block_hash)
        return by_hex[block_hash]

    return by_hex, fetch, fetched


def _names(blocks):
    return [b.blockHash.decode() for b in blocks]


def _cited_first(blocks):
    position = {b.blockHash: i for i, b in enumerate(blocks)}
    for block in blocks:
        cited = list(block.header.parentsHashList)
        cited += [j.latestBlockHash for j in block.justifications]
        for raw in cited:
            if raw in position:
                assert position[raw] < position[block.blockHash], (
                    f"{block.blockHash!r} comes before {raw!r}, which it cites"
                )


def test_block_dependencies_stop_at_held_blocks_by_hash():
    lfb = _block("lfb", 2, parents=["old"])
    sibling = _block("sib2", 2, parents=["old"])
    heartbeat = _block("hb3", 3, parents=["lfb"], justified=["sib2"])
    twin = _block("twin", 4, parents=["hb3"], justified=["hb3", "lfb"])
    _, fetch, _ = _dag(lfb, sibling, heartbeat, twin)
    held = {b"lfb".hex(), b"old".hex()}

    deps = block_dependencies(fetch, twin, held.__contains__)

    assert _names(deps) == ["sib2", "hb3"]


def test_block_dependencies_put_a_same_height_justification_first():
    a3 = _block("a3", 3, parents=["lfb"])
    b3 = _block("b3", 3, parents=["lfb"], justified=["a3"])
    twin = _block("twin", 4, parents=["b3"], justified=["b3", "a3"])
    _, fetch, _ = _dag(a3, b3, twin)

    deps = block_dependencies(fetch, twin, {b"lfb".hex()}.__contains__)

    assert sorted(_names(deps)) == ["a3", "b3"]
    _cited_first(deps)


def test_block_dependencies_follow_a_missing_chain_oldest_first():
    b3 = _block("b3", 3, parents=["lfb"])
    b4 = _block("b4", 4, parents=["b3"])
    twin = _block("twin", 5, parents=["b4"])
    _, fetch, _ = _dag(b3, b4, twin)

    assert _names(block_dependencies(fetch, twin, {b"lfb".hex()}.__contains__)) == ["b3", "b4"]


def test_block_dependencies_read_each_block_once_and_never_a_held_block():
    b3 = _block("b3", 3, parents=["lfb"], justified=["lfb"])
    c3 = _block("c3", 3, parents=["lfb"], justified=["b3"])
    twin = _block("twin", 4, parents=["b3", "c3", "lfb"], justified=["b3", "c3", "lfb"])
    _, fetch, fetched = _dag(b3, c3, twin)

    deps = block_dependencies(fetch, twin, {b"lfb".hex()}.__contains__)

    _cited_first(deps)
    assert sorted(fetched) == sorted([b"b3".hex(), b"c3".hex()])


def test_block_dependencies_skip_empty_hashes():
    twin = _block("twin", 4, justified=[""])
    _, fetch, fetched = _dag(twin)

    assert block_dependencies(fetch, twin, lambda h: False) == []
    assert fetched == []


def test_the_read_limit_stops_at_the_lfb_without_a_read():
    _, fetch, fetched = _dag(_block("lfb", 2))
    stop = read_limit(fetch, b"lfb".hex(), floor=0)

    assert stop(b"lfb".hex())
    assert fetched == []


def test_the_read_limit_stops_only_below_the_floor():
    _, fetch, _ = _dag(_block("b0", 0), _block("b1", 1), _block("b2", 2))
    stop = read_limit(fetch, b"lfb".hex(), floor=1)

    assert stop(b"b0".hex())
    assert not stop(b"b1".hex())
    assert not stop(b"b2".hex())


def test_the_read_limit_reads_a_sibling_of_the_lfb():
    lfb = _block("lfb", 7, parents=["b6"])
    sibling = _block("sib7", 7, parents=["b6"])
    hb = _block("hb8", 8, parents=["lfb"], justified=["sib7"])
    twin = _block("twin", 9, parents=["hb8"], justified=["lfb"])
    b6 = _block("b6", 6)
    _, fetch, _ = _dag(lfb, sibling, hb, twin, b6)

    deps = block_dependencies(fetch, twin, read_limit(fetch, b"lfb".hex(), floor=2))

    assert _names(deps) == ["b6", "sib7", "hb8"]


def _heights(*blocks):
    calls = []

    def read(low, high):
        calls.append((low, high))
        return sorted(
            (b for b in blocks if low <= b.blockNumber <= high), key=lambda b: b.blockNumber
        )

    return read, calls


def _info(sender, seq, number):
    return SimpleNamespace(sender=sender, seqNum=seq, blockNumber=number)


def test_latest_by_sender_finds_a_block_far_below_the_tip():
    found = _info("v1", 2, 4)
    others = [_info(f"v{2 + n % 3}", n, 5 + n) for n in range(40)]
    read, _ = _heights(found, *others)

    assert latest_by_sender(read, "v1", low=4, tip=44, page=50) is found


def test_latest_by_sender_takes_the_highest_sequence_number_across_pages():
    found = _info("v1", 2, 4)
    later = _info("v1", 3, 23)
    read, calls = _heights(found, later, _info("v2", 9, 30))

    assert latest_by_sender(read, "v1", low=4, tip=30, page=10) is later
    assert calls == [(4, 13), (14, 23), (24, 30)]


def test_latest_by_sender_takes_a_later_block_at_a_lower_height():
    earlier = _info("v1", 10, 50)
    later = _info("v1", 11, 49)
    read, _ = _heights(earlier, later, _info("v2", 3, 51))

    assert latest_by_sender(read, "v1", low=0, tip=51, page=50) is later


def test_latest_by_sender_keeps_the_first_block_read_of_equal_sequence_numbers():
    first = _info("v1", 4, 7)
    twin = _info("v1", 4, 8)
    read, _ = _heights(twin, first)

    assert latest_by_sender(read, "v1", low=0, tip=8, page=50) is first


def test_latest_by_sender_reads_nothing_when_low_is_above_tip():
    read, calls = _heights(_info("v1", 1, 3))

    assert latest_by_sender(read, "v1", low=5, tip=4, page=50) is None
    assert calls == []


def test_latest_by_sender_ignores_other_senders_and_returns_none_without_a_block():
    read, _ = _heights(_info("v2", 5, 6), _info("v3", 7, 7))

    assert latest_by_sender(read, "v1", low=0, tip=10, page=50) is None


def test_latest_by_sender_needs_a_positive_page():
    read, _ = _heights()

    with pytest.raises(ValueError):
        latest_by_sender(read, "v1", low=0, tip=1, page=0)
