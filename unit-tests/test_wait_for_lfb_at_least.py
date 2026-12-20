"""`wait_for_lfb_at_least` waits for a last finalized block at or above a height.

Genesis is height 0, so a node whose LFB is genesis satisfies a wait for 0. A
node that cannot answer has no LFB, and satisfies no wait at all.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration-tests"))

from test.infra.polling import wait_for_lfb_at_least  # noqa: E402


class _Node:
    name = "node"

    def __init__(self, block_number=None):
        self._block_number = block_number

    def last_finalized_block(self):
        if self._block_number is None:
            raise ConnectionError("node is not answering")
        return SimpleNamespace(blockInfo=SimpleNamespace(blockNumber=self._block_number))


def test_a_node_at_genesis_satisfies_a_wait_for_height_zero():
    assert wait_for_lfb_at_least(_Node(0), 0, timeout=0, interval=0) == 0


def test_a_node_above_the_height_returns_its_lfb():
    assert wait_for_lfb_at_least(_Node(7), 5, timeout=0, interval=0) == 7


def test_a_node_that_cannot_answer_satisfies_no_wait():
    with pytest.raises(TimeoutError, match="node is not answering"):
        wait_for_lfb_at_least(_Node(), 0, timeout=0, interval=0)
