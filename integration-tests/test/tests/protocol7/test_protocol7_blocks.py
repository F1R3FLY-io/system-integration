"""A shard at Casper protocol 7 finalizes deploys in v6 blocks.

Runs only in a session that selects protocol 7 (``--protocol-version 7``,
``protocol-7-suite.txt``). Every node must report protocol 7 when it starts,
or shard creation fails (``infra/protocol.py``).
"""

from __future__ import annotations

import sys

import pytest
from f1r3fly import crypto
from f1r3fly.crypto import gen_block_hash_from_block

from ...infra.assertions import assert_block_finalized_on_all_nodes
from ...infra.config import ShardConfig
from ...infra.keys import VALIDATOR1_ID, VALIDATOR2_ID, VALIDATOR3_ID
from ...infra.p2p_client import p2p_protocol_client
from ...infra.polling import wait_for_block_visible, wait_for_deploy_included
from ...infra.providers.docker import DockerProvider
from ...infra.shard import Shard

pytestmark = [pytest.mark.protocol_version(7), pytest.mark.xdist_group("protocol7")]

_HELLO = 'new stdout(`rho:io:stdout`) in { stdout!("protocol 7") }'


def test_protocol7_deploy_finalizes_in_a_v6_block(provider, timeouts) -> None:
    """A deploy's block finalizes on every node. The block's header names
    protocol 7, its body is a v6 body with no system deploys, and pyf1r3fly
    computes its hash the same way as the node.

    The test waits for the block, not for the deploy's finalization status:
    on f1r3node-rust PR #1118 at protocol 7, the status of a deploy in a
    finalized block stays ``Pending``."""
    if isinstance(provider, DockerProvider) and sys.platform != "linux":
        pytest.skip("Docker containers reach the test process only with native Linux networking")
    config = ShardConfig(
        bonds=[(VALIDATOR1_ID, 100), (VALIDATOR2_ID, 100), (VALIDATOR3_ID, 100)],
        heartbeat=True,
    )
    shard = Shard.create(provider, config, timeouts)
    try:
        v1 = shard.node("validator1")
        deploy_id = v1.deploy_string(_HELLO, VALIDATOR1_ID.private_key())
        block_hash = wait_for_deploy_included(v1, deploy_id, timeouts.deploy_inclusion).blockHash
        for node in shard.all_nodes:
            wait_for_block_visible(node, block_hash, timeouts.finalization)
        assert_block_finalized_on_all_nodes(
            shard.all_nodes, block_hash, timeout=timeouts.finalization * 5
        )
        with p2p_protocol_client(v1.p2p_reply_host, float(timeouts.command)) as client:
            block = client.block_request(block_hash, v1)

        assert block.header.version == 7, f"block header version {block.header.version}, not 7"
        assert block.body.HasField("v6"), "a protocol 7 block carries a v6 body"
        assert not block.body.systemDeploys, (
            f"a protocol 7 block carries no system deploys, found {len(block.body.systemDeploys)}"
        )
        assert deploy_id in [processed.deploy.sig.hex() for processed in block.body.deploys], (
            f"block {block_hash[:10]} does not carry deploy {deploy_id[:10]}"
        )
        assert gen_block_hash_from_block(block) == block.blockHash, (
            "pyf1r3fly's block hash diverged from the node's on a v6 block"
        )
        assert crypto.commitment_hash(crypto.block_commitment(block)) == block.blockHash, (
            "the block's commitment does not hash to the block's hash"
        )
    finally:
        shard.destroy()
