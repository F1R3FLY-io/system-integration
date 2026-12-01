"""assert_block_finalized_on_all_nodes polls through "Block not found".

A node that was paused or is behind does not have the block yet. With a
timeout, the assertion waits for it; at the deadline it fails and names the
node. With timeout=0 the client error is raised, as before.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from f1r3fly.client import F1r3flyClientException

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "integration-tests"))

from test.infra import assertions  # noqa: E402

BLOCK = "02d72569" + "0" * 56
NOT_FOUND = f"Block not found: {BLOCK}"


def finalized_block():
    return SimpleNamespace(
        blockInfo=SimpleNamespace(isFinalized=True, blockNumber=3, faultTolerance=0.5)
    )


class Node:
    """Raises "Block not found" for the first `misses` calls, then returns the block."""

    def __init__(self, name, misses):
        self.name = name
        self.misses = misses
        self.calls = 0

    def get_block(self, block_hash):
        self.calls += 1
        if self.misses is None or self.calls <= self.misses:
            raise F1r3flyClientException(f"Block not found: {block_hash}")
        return finalized_block()


def test_block_that_arrives_late_passes_within_the_timeout():
    late = Node("readonly", misses=2)
    assertions.assert_block_finalized_on_all_nodes(
        [Node("validator2", misses=0), late], BLOCK, timeout=5, interval=0.01
    )
    assert late.calls == 3


def test_block_missing_at_the_deadline_fails_and_names_the_node():
    with pytest.raises(AssertionError) as excinfo:
        assertions.assert_block_finalized_on_all_nodes(
            [Node("validator2", misses=0), Node("boot", misses=None)],
            BLOCK,
            timeout=0.05,
            interval=0.01,
        )
    message = str(excinfo.value)
    assert "boot" in message
    assert NOT_FOUND in message
    assert "validator2" not in message


def test_without_a_timeout_block_not_found_is_raised():
    node = Node("boot", misses=None)
    with pytest.raises(F1r3flyClientException, match="Block not found"):
        assertions.assert_block_finalized_on_all_nodes([node], BLOCK)
    assert node.calls == 1
