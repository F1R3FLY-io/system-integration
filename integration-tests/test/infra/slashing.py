"""Slashing invariants that the slashing suite checks at each epoch boundary.

The functions here take values that the suite reads from the nodes and
return a failure description, or ``None`` when the invariant holds.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple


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
