# test_protocol7_blocks

## Purpose
Verifies that a shard at Casper protocol 7 finalizes a deploy in a v6 block, and that pyf1r3fly hashes that block the same way as the node.

## Tests (1)
- `test_protocol7_deploy_finalizes_in_a_v6_block`: the block that holds a deploy finalizes on every node. The block names protocol 7 in its header, carries a v6 body and no system deploys, and hashes with `gen_block_hash_from_block` to its own `blockHash`. Its commitment (`block_commitment`) hashes to the same value.

## Setup
A session at protocol 7 (`--protocol-version 7`), so the nodes start from per-session copies of the node configs with `protocol-version = 7`. Three validators of stake 100 each, heartbeat on. Every node must report protocol 7 when it starts, or shard creation fails.

## Key assertions
- The block that includes the deploy is visible and finalized on every node. The test waits for the block, not for the deploy's finalization status: on f1r3node-rust PR #1118 (`b13ed0f55`) at protocol 7, the status of a deploy in a finalized block stays `Pending`, although the node logs its `finalized_inclusion`.
- `header.version == 7`, `body.v6` is set, and `body.systemDeploys` is empty: on protocol 7 the v6 executor records offences as v6 evidence, not as system deploys.
- pyf1r3fly's block hash and commitment hash equal the node's `blockHash`.

## Infrastructure used
`infra/protocol.py` (per-session configs and the startup check), `Shard.create`, `wait_for_deploy_included`, `wait_for_block_visible`, `assert_block_finalized_on_all_nodes` and `infra/p2p_client.NodeClient.block_request`. Under Docker the test skips on a non-Linux host, as `test_slash` does, because the nodes reach the test's P2P client only with native Linux networking.

## Related
- [test_slash.md](test_slash.md): the protocol 1 slashing suite. Its protocol 7 variants wait for pyf1r3fly support for v6 evidence.
