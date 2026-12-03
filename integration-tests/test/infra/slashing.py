"""Slashing invariants and reissue data that the slashing suite reads at each
epoch boundary.

The functions here take values that the suite reads from the nodes. The
invariant checks return a failure description, or ``None`` when the
invariant holds.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple

_HEX_LIST = r"[0-9a-f]+(?:, [0-9a-f]+)*"
_MERGE_REJECTION = re.compile(
    rf"DagMerger rejected (\d+) slashes(?: \(parents \[({_HEX_LIST})\], base [0-9a-f]+\))?: "
    rf"({_HEX_LIST})"
)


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


@dataclass(frozen=True)
class MergeRejection:
    """One ``DagMerger rejected <N> slashes`` log line.

    ``carriers`` holds the first 16 hex characters of the hash of each block
    whose slash the merge rejected. A slash deploy's id is the hash of the
    block that carries it and a slash marker. ``parents`` holds the same
    prefixes for the parents of the merge, or ``None`` if the node build
    does not log them.
    """

    carriers: Tuple[str, ...]
    parents: Optional[FrozenSet[str]] = None


def merge_rejections(lines: Iterable[str]) -> List[MergeRejection]:
    """The slash rejections in a node's log, in the format with or without
    the parents of the merge."""
    found: List[MergeRejection] = []
    for line in lines:
        match = _MERGE_REJECTION.search(line)
        if match is None:
            continue
        count, parents, carriers = match.group(1), match.group(2), match.group(3)
        prefixes = tuple(carriers.split(", "))
        assert len(prefixes) == int(count), f"malformed merge rejection: {line}"
        found.append(
            MergeRejection(
                carriers=prefixes,
                parents=None if parents is None else frozenset(parents.split(", ")),
            )
        )
    return found


@dataclass(frozen=True)
class Reissues:
    """The finalized slash deploys for one evidence, by what came before them."""

    total: int
    rejected: List[str]
    after_rejection: List[str]
    duplicates: List[str]
    unknown: List[str]

    @property
    def on_ancestor(self) -> int:
        return len(self.after_rejection) + len(self.duplicates) + len(self.unknown)

    def summary(self) -> str:
        return (
            f"{self.total} finalized slash deploy(s), {len(self.rejected)} rejected by a merge "
            f"{self.rejected}, {self.on_ancestor} on a slashing ancestor "
            f"({len(self.after_rejection)} after a merge rejection {self.after_rejection}, "
            f"{len(self.duplicates)} after the slash took effect {self.duplicates}, "
            f"{len(self.unknown)} unknown {self.unknown})"
        )


def assert_reissues_allowed(classified: Reissues, context: str) -> None:
    """Fail unless each slash on a slashing ancestor came after a merge
    rejection. The specification permits that reissue: the merge that gave
    the block its pre-state rejected the ancestor's slash, so the offender
    kept its bond there. A reissue after the slash took effect, or one that
    the log cannot explain, fails."""
    problems = []
    if classified.duplicates:
        problems.append(f"slashed again after the slash took effect in {classified.duplicates}")
    if classified.unknown:
        problems.append(f"slashed again with no logged merge rejection in {classified.unknown}")
    assert not problems, f"{context}: {'; '.join(problems)}"


def classify_reissues(
    slashing: Sequence[Tuple[str, Optional[str]]],
    parents: Mapping[str, Sequence[str]],
    rejections: Sequence[MergeRejection],
) -> Reissues:
    """Classify each finalized slashing block, given as ``(block hash, its
    slashing ancestor or None)``, against the merge rejections.

    ``parents`` maps each block on a slashing ancestor to its parent hashes.
    A block's pre-state is the merge of its parents.

    - After a merge rejection: the merge of the block's parents rejected the
      ancestor's slash. The node logs this only with the parents of the merge.
    - After the slash took effect: no merge rejected the ancestor's slash.
      The pre-state had the slash, so the proposer slashed again.
    - Unknown: a merge rejected the ancestor's slash, and the log does not
      show whether this block's pre-state had it. A merge of other parents
      logs nothing when a parent's own pre-state already lacked the slash,
      so a missing line for the block's parent set does not show that the
      slash took effect.
    """
    rejected = {prefix[:16] for r in rejections for prefix in r.carriers}
    after_rejection, duplicates, unknown = [], [], []
    for block_hash, ancestor in slashing:
        if ancestor is None:
            continue
        label = block_hash[:10]
        if ancestor[:16] not in rejected:
            duplicates.append(label)
            continue
        own = frozenset(p[:16] for p in parents.get(block_hash, ()))
        if any(r.parents == own and ancestor[:16] in r.carriers for r in rejections):
            after_rejection.append(label)
        else:
            unknown.append(label)
    return Reissues(
        total=len(slashing),
        rejected=[block_hash[:10] for block_hash, _ in slashing if block_hash[:16] in rejected],
        after_rejection=after_rejection,
        duplicates=duplicates,
        unknown=unknown,
    )
