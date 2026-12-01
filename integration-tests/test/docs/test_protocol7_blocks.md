# test_protocol7_blocks

## Purpose
Verifies that a shard at Casper protocol 7 finalizes a deploy in a v6 block, that the deploy's effect reaches the finalized state, and that pyf1r3fly hashes the block the same way as the node.

## Tests (1)
- `test_protocol7_deploy_finalizes_in_a_v6_block`: a deploy writes a unique value to a unique channel. The block that holds it finalizes on every node, and the value appears in the observer's finalized state. The block names protocol 7 in its header, carries a v6 body and no system deploys, and hashes with `gen_block_hash_from_block` to its own `blockHash`. Its commitment (`block_commitment`) hashes to the same value.

## Setup
A session at protocol 7 (`--protocol-version 7`), so the nodes start from per-session copies of the node configs with `protocol-version = 7`. Three validators of stake 100 each and a read-only observer, heartbeat on. Every node must report protocol 7 when it starts, or shard creation fails.

## Key assertions
- The block that includes the deploy is visible and finalized on every node.
- The deploy's value is on its channel in the observer's finalized state. A block can carry a deploy whose execution failed, so the signature alone does not show that the deploy ran.
- `header.version == 7`, `body.v6` is set, and `body.systemDeploys` is empty: on protocol 7 the v6 executor records offences as v6 evidence, not as system deploys.
- pyf1r3fly's block hash and commitment hash equal the node's `blockHash`.

## Protocol 7 behavior the test depends on
Observed on f1r3node-rust PR #1118 (`b13ed0f55`):
- A protocol 7 block's state hashes do not include its own deploys. The block that carries the deploy has equal pre- and post-state hashes and reports the deploy's `cost` as 0; the deploy's effect appears in the state of a block about eight heights later. The test therefore polls the finalized state, not the state at the deploy's block.
- The deploy's finalization status can stay `Pending` after its block finalizes. The test waits for the block, not for the status.

The test allows no forbidden log pattern. Before f1r3node-rust `aa6ded419`, the observer's block-report pre-cache replayed a protocol 7 block as a legacy block and logged "Unable to consume results of system deploy" (`UnableToConsumeSystemDeploy`); from that commit the node reports a protocol 7 block as unavailable for block reports.

## Infrastructure used
`infra/protocol.py` (per-session configs and the startup check), `Shard.create`, `wait_for_deploy_included`, `wait_for_block_visible`, `assert_block_finalized_on_all_nodes`, `Node.read_channel`, `poll_until` and `infra/p2p_client.NodeClient.block_request`. Under Docker the test skips on a non-Linux host, as `test_slash` does, because the nodes reach the test's P2P client only with native Linux networking.

## Related
- [test_slash.md](test_slash.md): the protocol 1 slashing suite. Its protocol 7 variants wait for pyf1r3fly support for v6 evidence.
