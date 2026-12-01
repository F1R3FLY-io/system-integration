"""assert_block_finalized_on_all_nodes polls through "Block not found".

A node that was paused or is behind does not have the block yet. With a
timeout, the assertion waits for it; at the deadline it fails and names the
node. With timeout=0 the client error is raised, as before.
"""

import sys
import time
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
    """Raises `error` for the first `misses` calls, then returns the block.

    `error` defaults to the node's response for a hash it does not have.
    """

    def __init__(self, name, misses, error=None):
        self.name = name
        self.misses = misses
        self.error = error
        self.calls = []

    def get_block(self, block_hash):
        self.calls.append(time.monotonic())
        if self.misses is None or len(self.calls) <= self.misses:
            raise F1r3flyClientException(self.error or f"Block not found: {block_hash}")
        return finalized_block()


def test_block_that_arrives_late_passes_within_the_timeout():
    late = Node("readonly", misses=2)
    assertions.assert_block_finalized_on_all_nodes(
        [Node("validator2", misses=0), late], BLOCK, timeout=5, interval=0.01
    )
    assert len(late.calls) == 3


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
    assert len(node.calls) == 1


def test_no_lookup_starts_after_the_deadline():
    """An interval longer than the timeout does not give the node more time."""
    timeout = 0.2
    late = Node("readonly", misses=1)
    start = time.monotonic()
    assertions.assert_block_finalized_on_all_nodes([late], BLOCK, timeout=timeout, interval=30)
    assert len(late.calls) == 2
    assert late.calls[-1] - start < timeout + 0.1


def test_other_errors_that_mention_block_not_found_are_raised():
    """Only the node's exact response for the requested hash is retried."""
    error = "'Block not found' is not valid block hash"
    node = Node("boot", misses=None, error=error)
    with pytest.raises(F1r3flyClientException, match="is not valid block hash"):
        assertions.assert_block_finalized_on_all_nodes([node], BLOCK, timeout=5, interval=0.01)
    assert len(node.calls) == 1
