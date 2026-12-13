"""How a validator's chain continues after its node restarts or is restored.

A node restarted with its data and signing record continues its sequence. A
node restored from peers without its signing record recovers first: its first
block carries a ``Recovery`` statement naming the highest block of it that
its peers committed to holding. Either way it never signs a sequence number
again.
"""

from typing import Any, Dict

from .p2p_client import NodeClient
from .polling import poll_until
from .types import ValidatorIdentity

# Below the node's default max-blocks-limit (100), which clamps a height range.
_HEIGHT_PAGE = 50


def blocks_of(observer, identity: ValidatorIdentity) -> Dict[str, Any]:
    """Every block of ``identity`` that ``observer`` holds, by hash. A later
    block of a sender can be at a lower height than an earlier one, so every
    height is read."""
    tip = max((b.blockNumber for b in observer.get_blocks(1)), default=0)
    return {
        b.blockHash: b
        for low in range(0, tip + 1, _HEIGHT_PAGE)
        for b in observer.get_blocks_by_heights(low, min(low + _HEIGHT_PAGE - 1, tip))
        if b.sender == identity.public_hex
    }


def assert_sequence_resumed(
    client: NodeClient,
    observer,
    identity: ValidatorIdentity,
    before: Dict[str, Any],
    recovered: bool,
    timeout: float,
) -> None:
    """``identity``'s first new block after its node stopped, when
    ``observer`` held ``before`` of its blocks, is above every one of them,
    and carries a ``Recovery`` statement exactly when ``recovered``: one that
    recovered to its latest block, the highest its peers held."""
    latest = max(before.values(), key=lambda b: b.seqNum)

    def _first_new():
        new = [b for h, b in blocks_of(observer, identity).items() if h not in before]
        return min(new, key=lambda b: b.seqNum) if new else None

    first = poll_until(
        predicate=_first_new,
        timeout=timeout,
        interval=2.0,
        description=f"{identity.name}'s first block after its node stopped",
    )
    assert first.seqNum > latest.seqNum, (
        f"{identity.name} signed sequence number {first.seqNum} again: its latest block "
        f"before the stop was at {latest.seqNum}"
    )
    block = client.block_request(first.blockHash, observer)
    recoveries = [
        statement.recovery
        for statement in block.body.statements
        if statement.WhichOneof("statement") == "recovery"
    ]
    if recovered:
        assert len(recoveries) == 1, (
            f"{identity.name}'s first block after the restore carries {len(recoveries)} "
            f"recoveries, not 1"
        )
        assert recoveries[0].recoveredTo.hex() == latest.blockHash, (
            f"{identity.name} recovered to {recoveries[0].recoveredTo.hex()[:10]}, not to its "
            f"latest block {latest.blockHash[:10]}"
        )
    else:
        assert not recoveries, f"{identity.name} recovered after a restart that kept its record"
