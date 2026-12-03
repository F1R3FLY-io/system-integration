"""Slashing invariants and reissue data that the slashing suite reads at each
epoch boundary.

The functions here take values that the suite reads from the nodes. The
invariant checks return a failure description, or ``None`` when the
invariant holds.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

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
    no_rejection_logged: List[str]
    unknown: List[str]

    @property
    def on_ancestor(self) -> int:
        return len(self.after_rejection) + len(self.no_rejection_logged) + len(self.unknown)

    def summary(self) -> str:
        return (
            f"{self.total} finalized slash deploy(s), {len(self.rejected)} rejected by a merge "
            f"{self.rejected}, {self.on_ancestor} on a slashing ancestor "
            f"({len(self.after_rejection)} after a merge rejection {self.after_rejection}, "
            f"{len(self.no_rejection_logged)} with no rejection logged {self.no_rejection_logged}, "
            f"{len(self.unknown)} unknown {self.unknown})"
        )


def pre_state_stake(client, offender_hex: str, block_hash: str) -> Union[int, str]:
    """The offender's stake in the pre-state of ``block_hash``, or the error
    of the read. ``client`` is a pyf1r3fly client of a read-only node. The
    read runs PoS ``getBonds`` on the block's ``preStateHash``, the state
    that the block's deploys and the proposer's slash filter used. A "block
    not found" error can mean that block-store GC deleted the block."""
    from f1r3fly.par import par_as_map
    from f1r3fly.pos import READ_RHO_TPL, render_contract_template

    term = render_contract_template(READ_RHO_TPL, {"method": "getBonds"})
    try:
        result = client.exploratory_deploy(term, block_hash, usePreStateHash=True)
        return int(par_as_map(result[0]).get(offender_hex, 0))
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"


def record_pre_state_stakes(
    client,
    offender_hex: str,
    reissues: Sequence[Tuple[str, Optional[str]]],
    stakes: Dict[str, Union[int, str]],
) -> None:
    """Add to ``stakes`` the pre-state stake of each block in ``reissues``
    that has a slashing ancestor. A block whose earlier read failed is read
    again. A stake that was read is kept."""
    for block_hash, ancestor in reissues:
        if ancestor is not None and not isinstance(stakes.get(block_hash), int):
            stakes[block_hash] = pre_state_stake(client, offender_hex, block_hash)


def assert_reissues_allowed(pre_state_stakes: Mapping[str, Union[int, str]], context: str) -> None:
    """Fail unless the offender still had stake in the pre-state of each
    block that slashes it on top of a slashing ancestor.

    ``pre_state_stakes`` maps each such block's hash to the offender's stake
    in the block's pre-state, or to the error of a read that failed. The
    proposer slashes a validator only if it has stake in that state, so a
    reissue with stake there is the reissue that the specification permits:
    the merge that made the pre-state did not keep the earlier slash. Stake
    0 means the slash had taken effect, and a failed read leaves the reissue
    unexplained. Both fail."""
    took_effect = sorted(
        h[:10] for h, stake in pre_state_stakes.items() if isinstance(stake, int) and stake <= 0
    )
    unread = sorted(
        f"{h[:10]}: {stake}" for h, stake in pre_state_stakes.items() if not isinstance(stake, int)
    )
    problems = []
    if took_effect:
        problems.append(f"slashed again with no stake in the pre-state of {took_effect}")
    if unread:
        problems.append(f"the pre-state stake could not be read for {unread}")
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
    - No rejection logged: no log line rejects the ancestor's slash. This
      does not show that the pre-state had the slash, because a cached
      merge logs nothing.
    - Unknown: a merge rejected the ancestor's slash, and the log does not
      show whether this block's pre-state had it. A merge of other parents
      logs nothing when a parent's own pre-state already lacked the slash,
      so a missing line for the block's parent set does not show that the
      slash took effect.
    """
    rejected = {prefix[:16] for r in rejections for prefix in r.carriers}
    after_rejection, no_rejection_logged, unknown = [], [], []
    for block_hash, ancestor in slashing:
        if ancestor is None:
            continue
        label = block_hash[:10]
        if ancestor[:16] not in rejected:
            no_rejection_logged.append(label)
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
        no_rejection_logged=no_rejection_logged,
        unknown=unknown,
    )
