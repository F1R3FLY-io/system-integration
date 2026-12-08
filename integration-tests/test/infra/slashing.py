"""Slashing invariants and reissue data that the slashing suite reads at each
epoch boundary.

The functions here take values that the suite reads from the nodes. The
invariant checks return a failure description, or ``None`` when the
invariant holds.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
    Collection,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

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
    """The offender's slashable stake in the pre-state of ``block_hash``, or
    the error of the read. ``client`` is a pyf1r3fly client of a read-only
    node.

    The reads run on the block's ``preStateHash``, the state that the
    block's deploys and the proposer's slash filter used. The stake is the
    offender's bond (PoS ``getBonds``) plus its withdrawn stake that is
    still in quarantine (the first element of its PoS ``getWithdrawers``
    entry). The node's slash filter uses the same sum. A "block not found"
    error can mean that block-store GC deleted the block."""
    from f1r3fly.par import par_as_map
    from f1r3fly.pos import READ_RHO_TPL, render_contract_template

    def read(method: str) -> Mapping:
        term = render_contract_template(READ_RHO_TPL, {"method": method})
        return par_as_map(client.exploratory_deploy(term, block_hash, usePreStateHash=True)[0])

    try:
        bond = int(read("getBonds").get(offender_hex, 0))
        withdrawn = read("getWithdrawers").get(offender_hex)
        return bond + (int(withdrawn[0]) if withdrawn else 0)
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"


def record_pre_state_stakes(
    client,
    offender_hex: str,
    reissues: Sequence[Tuple[str, Sequence[str]]],
    stakes: Dict[str, Union[int, str]],
) -> None:
    """Add to ``stakes`` the pre-state stake of each block in ``reissues``
    that has a slashing ancestor. A block whose earlier read failed is read
    again. A stake that was read is kept."""
    for block_hash, ancestors in reissues:
        if ancestors and not isinstance(stakes.get(block_hash), int):
            stakes[block_hash] = pre_state_stake(client, offender_hex, block_hash)


def block_dependencies(
    fetch: Callable[[str], Any], root: Any, holds: Callable[[str], bool]
) -> List[Any]:
    """The blocks that ``root`` depends on through its parents and its
    justifications, and through theirs, that ``holds`` does not accept, each
    after every block that it cites. ``fetch`` returns the block for a hex
    hash. ``holds`` takes a hex hash; the walk does not go past a block that
    ``holds`` accepts. Each block is read at most once."""
    ordered: List[Any] = []
    seen = set()

    def visit(block: Any) -> None:
        cited = list(block.header.parentsHashList)
        cited += [j.latestBlockHash for j in block.justifications]
        for raw in cited:
            block_hash = raw.hex()
            if not block_hash or block_hash in seen:
                continue
            seen.add(block_hash)
            if holds(block_hash):
                continue
            dependency = fetch(block_hash)
            visit(dependency)
            ordered.append(dependency)

    visit(root)
    return ordered


def read_limit(read: Callable[[str], Any], lfb: str, floor: int) -> Callable[[str], bool]:
    """A ``holds`` check for ``block_dependencies`` that limits a read from a
    node: the walk stops at the last finalized block ``lfb``, which every
    node holds, and at blocks below block number ``floor``. ``read``
    returns the block for a hex hash."""
    return lambda block_hash: block_hash == lfb or read(block_hash).body.state.blockNumber < floor


def latest_by_sender(
    read_heights: Callable[[int, int], Iterable[Any]], sender: str, low: int, tip: int, page: int
) -> Optional[Any]:
    """The block of ``sender`` with the highest ``seqNum`` at heights ``low``
    to ``tip``, both included, or None if there is none (also when ``low`` is
    above ``tip``). Of blocks with the same ``seqNum``, the first one read is
    kept. ``read_heights(a, b)`` returns the blocks at heights ``a`` to
    ``b``; each call covers ``page`` heights or fewer, so that the node does
    not clamp the result.

    The node gives a block the number of its highest parent plus 1, and the
    parents need not include the sender's previous block. Thus a later block
    of a sender can be at a lower height than an earlier one: ``low`` must
    be below every block that can be the latest."""
    if page < 1:
        raise ValueError(f"page must be positive, got {page}")
    latest = None
    for start in range(low, tip + 1, page):
        for block in read_heights(start, min(start + page - 1, tip)):
            if block.sender == sender and (latest is None or block.seqNum > latest.seqNum):
                latest = block
    return latest


def rejected_slashes(rejections: Iterable[MergeRejection]) -> FrozenSet[str]:
    """The 16-character hash prefix of each block whose slash a merge
    rejected."""
    return frozenset(prefix[:16] for r in rejections for prefix in r.carriers)


def assert_reissues_allowed(
    pre_state_stakes: Mapping[str, Union[int, str]],
    ancestors: Mapping[str, Sequence[str]],
    rejected: Collection[str],
    unread_logs: Sequence[str],
    context: str,
) -> None:
    """Fail unless each block that slashes the offender on top of a slashing
    ancestor is a reissue that the specification permits.

    ``ancestors`` maps each such block's hash to its slashing ancestors.
    ``pre_state_stakes`` maps the block's hash to the offender's slashable
    stake in the block's pre-state, or to the error of a read that failed.
    ``rejected`` is :func:`rejected_slashes` for the logs of all nodes, and
    ``unread_logs`` names each node whose log could not be read.

    A reissue passes only if both conditions are true:

    - the offender has stake in the block's pre-state. The proposer slashes
      a validator only if it has stake there. Stake 0 means the slash had
      taken effect. A failed read fails;
    - a merge on some node rejected the slash of each slashing ancestor.
      The specification permits a reissue only after a merge rejection. A
      line on any node is sufficient, because a cached merge logs nothing
      and the line was written when the merge first ran. With no such line,
      the effect of a finalized slash was lost without a rejection.
    """
    took_effect = sorted(
        h[:10] for h, stake in pre_state_stakes.items() if isinstance(stake, int) and stake <= 0
    )
    unread = sorted(
        f"{h[:10]}: {stake}" for h, stake in pre_state_stakes.items() if not isinstance(stake, int)
    )
    no_stake_read = sorted(h[:10] for h in ancestors if h not in pre_state_stakes)
    unrejected = sorted(
        f"{h[:10]} on {a[:10]}"
        for h, slashing in ancestors.items()
        for a in slashing
        if a[:16] not in rejected
    )
    problems = []
    if took_effect:
        problems.append(f"slashed again with no stake in the pre-state of {took_effect}")
    if unread:
        problems.append(f"the pre-state stake could not be read for {unread}")
    if no_stake_read:
        problems.append(f"the pre-state stake was not read for {no_stake_read}")
    if unrejected and unread_logs:
        problems.append(
            f"no readable log has a merge rejection for {unrejected}, and the logs of "
            f"{list(unread_logs)} could not be read"
        )
    elif unrejected:
        problems.append(f"reissue without a merge rejection: {unrejected}")
    assert not problems, f"{context}: {'; '.join(problems)}"


def classify_reissues(
    slashing: Sequence[Tuple[str, Sequence[str]]],
    parents: Mapping[str, Sequence[str]],
    rejections: Sequence[MergeRejection],
) -> Reissues:
    """Classify each finalized slashing block, given as ``(block hash, its
    slashing ancestors)``, against the merge rejections. The classes are
    report data. :func:`assert_reissues_allowed` gives pass or fail.

    ``parents`` maps each block on a slashing ancestor to its parent hashes.
    A block's pre-state is the merge of its parents.

    - After a merge rejection: a merge of the block's parents rejected the
      slash of each ancestor. The node logs this only with the parents of
      the merge.
    - No rejection logged: no log line rejects the slash of one or more
      ancestors.
    - Unknown: a merge rejected the slash of each ancestor, and no line has
      the block's parent set. A cached merge logs nothing, and the merge
      can depend on the block's snapshot, so the lines can be from a merge
      of other parents.
    """
    rejected = rejected_slashes(rejections)
    after_rejection, no_rejection_logged, unknown = [], [], []
    for block_hash, ancestors in slashing:
        if not ancestors:
            continue
        label = block_hash[:10]
        if any(a[:16] not in rejected for a in ancestors):
            no_rejection_logged.append(label)
            continue
        own = frozenset(p[:16] for p in parents.get(block_hash, ()))
        if all(
            any(r.parents == own and a[:16] in r.carriers for r in rejections) for a in ancestors
        ):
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
