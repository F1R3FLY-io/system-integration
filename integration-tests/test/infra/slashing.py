"""Slashing invariants and reissue data that the slashing suite reads at each
epoch boundary.

The functions here take values that the suite reads from the nodes. The
invariant checks return a failure description, or ``None`` when the
invariant holds.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Collection, Dict, Iterable, List, Optional, Sequence, Tuple

_MERGE_REJECTION = re.compile(r"DagMerger rejected (\d+) slashes: ([0-9a-f]+(?:, [0-9a-f]+)*)")


def epoch_boundaries(low: int, high: int, epoch_length: int) -> List[int]:
    """The heights above ``low`` and up to ``high`` at which an epoch closes."""
    assert epoch_length > 0, f"epoch length {epoch_length} is not positive"
    first = (low // epoch_length + 1) * epoch_length
    return list(range(first, high + 1, epoch_length))


def zero_stake_members(bonds: Dict[str, int]) -> List[str]:
    """The validators in a block's bonds field that have no stake."""
    return sorted(key for key, stake in bonds.items() if stake <= 0)


def moved_once(series: Sequence[Tuple[int, int, int]], bond: int) -> Optional[str]:
    """Whether a slash moved the offender's ``bond`` to the coop vault once.

    ``series`` holds ``(height, offender stake, coop vault balance)`` for
    consecutive blocks of the finalized chain, lowest first. The stake must
    start at ``bond`` and drop to 0 in one block, the coop balance must rise
    by ``bond`` in that block, and nothing else may change either value.
    """
    if bond <= 0:
        return f"the offender had no stake to slash (bond {bond})"
    if len(series) < 2:
        return f"{len(series)} finalized block(s) read; a slash needs a block before it"
    first, last = series[0], series[-1]
    if first[1] != bond:
        return f"stake at #{first[0]} is {first[1]}, not the bond {bond}"
    if last[1] != 0:
        return f"stake at #{last[0]} is {last[1]}, not 0"
    moves = []
    for (_, stake_before, coop_before), (height, stake, coop) in zip(series, series[1:]):
        if (stake_before, stake) == (bond, 0) and coop - coop_before == bond:
            moves.append(height)
        elif stake != stake_before or coop != coop_before:
            return (
                f"at #{height} stake went {stake_before} -> {stake} and the coop vault "
                f"{coop_before} -> {coop}; only one move of {bond} is allowed"
            )
    if len(moves) != 1:
        return f"the bond moved {len(moves)} times, at {moves}"
    return None


def rejected_slash_carriers(lines: Iterable[str]) -> List[str]:
    """The slashes that a node's DAG merges rejected, from its log.

    The node logs ``DagMerger rejected <N> slashes: <sig8>, ...``. A slash
    deploy's id is the hash of the block that carries it and a slash marker,
    so each ``<sig8>`` is the first 16 hex characters of that block's hash.
    """
    carriers: List[str] = []
    for line in lines:
        match = _MERGE_REJECTION.search(line)
        if match is None:
            continue
        prefixes = match.group(2).split(", ")
        assert len(prefixes) == int(match.group(1)), f"malformed merge rejection: {line}"
        carriers.extend(prefixes)
    return carriers


@dataclass(frozen=True)
class Reissues:
    """The finalized slash deploys for one evidence, by what came before them."""

    total: int
    rejected: List[str]
    unknown: List[str]
    duplicates: List[str]

    @property
    def on_ancestor(self) -> int:
        return len(self.unknown) + len(self.duplicates)

    def summary(self) -> str:
        return (
            f"{self.total} finalized slash deploy(s), {len(self.rejected)} rejected by a merge "
            f"{self.rejected}, {self.on_ancestor} on a slashing ancestor ({len(self.duplicates)} "
            f"after the slash took effect {self.duplicates}, {len(self.unknown)} unknown "
            f"{self.unknown})"
        )


def classify_reissues(
    slashing: Sequence[Tuple[str, Optional[str]]], rejected_carriers: Collection[str]
) -> Reissues:
    """Classify each finalized slashing block, given as ``(block hash, its
    slashing ancestor or None)``, against the merge rejections.

    If no merge rejected the ancestor's slash, every merge kept it, so the
    block's pre-state already had the slash: the block is a duplicate. If a
    merge rejected it, the log does not name that merge, so the block's
    pre-state is not known: the block is unknown.
    """
    rejected = {prefix[:16] for prefix in rejected_carriers}
    unknown, duplicates = [], []
    for block_hash, ancestor in slashing:
        if ancestor is None:
            continue
        target = unknown if ancestor[:16] in rejected else duplicates
        target.append(block_hash[:10])
    return Reissues(
        total=len(slashing),
        rejected=[block_hash[:10] for block_hash, _ in slashing if block_hash[:16] in rejected],
        unknown=unknown,
        duplicates=duplicates,
    )
