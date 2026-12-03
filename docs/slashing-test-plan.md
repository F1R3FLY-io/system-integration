# Slashing — Production Readiness & Test Plan

## Rust Node: Slashing Pipeline (Pure Rust)

The full slashing pipeline has been ported to Rust. Key source files:

| Component | File | What It Does |
|-----------|------|-------------|
| Block validation (17+ checks) | `casper/src/rust/validate.rs` | `block_number()`, `sequence_number()`, `parents()`, `block_hash()`, `shard_identifier()`, `neglected_invalid_block()`, `bonds_cache()` |
| InvalidBlock enum | `casper/src/rust/block_status.rs` | All 17 slashable offense types + `is_slashable()` method |
| Equivocation detection | `casper/src/rust/equivocation_detector.rs` | `check_equivocations()`, `check_neglected_equivocations_with_update()`, recursive detection |
| Recording invalid blocks | `casper/src/rust/multi_parent_casper_impl.rs` (line ~1066) | Logs `"Recording invalid block {hash} for {InvalidBlockType:?}"` and stores in DAG |
| SlashDeploy generation | `casper/src/rust/blocks/proposer/block_creator.rs` (line ~291) | `prepare_slashing_deploys()` reads `invalid_latest_messages` from DAG, creates `SlashDeploy` per offender |
| SlashDeploy execution | `casper/src/rust/util/rholang/costacc/slash_deploy.rs` | Rholang source calls `@PoS!("slash", ...)` |
| PoS contract | `PoS.rhox` (Rholang, shared with Scala) | Sets bond to 0, confiscates funds, removes from active set |

## Known Gaps (Node-Side)

### 1. IgnorableEquivocation DOS Vector

`block_status.rs` line 39 has a TODO:
> "Make IgnorableEquivocation slashable again... The above will become a DOS vector if we don't fix."

Currently, equivocations that aren't pulled in as dependencies are ignored rather than slashed. An attacker could create equivocating blocks that other validators can safely ignore, flooding the network without penalty. This was a known issue inherited from Scala.

### 2. No Configurable Slashing Parameters

Everything is hardcoded:
- No threshold (one strike = full forfeiture)
- No graduated penalties
- No cool-down between slashes
- Parameters locked at genesis in the PoS contract

Whether this needs to change depends on production requirements. Configurable thresholds would require PoS contract changes (Rholang), not just node config.

### 3. No Slashing Documentation

No formal documentation exists beyond source code. See `docs/slashing-mechanism.md` for the summary created from code analysis.

### 4. Log Format Difference from Scala

Rust node logs: `"Recording invalid block {hash} for {InvalidBlockType:?}"`

The `:?` debug format prints the Rust enum variant name (e.g., `InvalidBlockHash`). The Scala node used a slightly different format. Tests need to match the Rust format when checking logs.

## Test Infrastructure: What Needs to Change

### Current State of test_slash.py

The existing `test_slash.py` is **completely broken** — it was written for the legacy Scala test infrastructure and has never been ported:

- Imports `ready_bootstrap_with_network` and `bootstrap_connected_peer` — functions that no longer exist in `rnode.py`
- Calls `conftest.testing_context()` with parameters it doesn't accept (bootstrap_key, peers_keys, etc.)
- `Node.get_peer_node_ip()` method doesn't exist on current Node class
- Not in `pyproject.toml` test list or any CI workflow
- References `/opt/docker/examples/tut-hello.rho` (container path that may not exist in Rust image)

### What Works

- `node_client.py` — the transport layer client (`NodeClient`) is intact
- `routing.proto` — identical between Scala and Rust nodes
- The Rust node handles `BlockMessage` and `BlockRequest` packets in `engine/running.rs` (lines ~161, ~214)
- The Rust node streams blocks back via `stream_message_to_peer` in response to `BlockRequest`

### Required Changes

#### 1. Add `get_peer_node_ip()` to Node class (`rnode.py`)

The `NodeClient` needs to resolve container IPs on the Docker network. Add a method to the current Node class that extracts the container's IP from Docker attributes:

```python
def get_peer_node_ip(self, network_name: str) -> str:
    """Get this container's IP on the given Docker network."""
    self.container.reload()
    networks = self.container.attrs['NetworkSettings']['Networks']
    for name, config in networks.items():
        if network_name in name:
            return config['IPAddress']
    raise ValueError(f"Container {self.name} not connected to network {network_name}")
```

#### 2. Rewrite test_slash.py to use `start_custom_shard`

Replace legacy infrastructure with current custom shard pattern:

- Use `start_custom_shard()` from conftest (same pattern as `test_asymmetric_bonds.py`)
- Use unique port base (e.g., 40900) to avoid conflicts with other custom shard tests
- Use `pytestmark = pytest.mark.xdist_group("custom")` for proper test isolation
- 2 validators minimum (3 for justification test), heartbeat disabled, FTT=-1
- Replace `/opt/docker/examples/tut-hello.rho` with `deploy_string('new x in { x!(1) }', key)`

#### 3. Update `node_protocol_client` usage

- Pass custom shard's network name (`f1r3fly-test-custom`) instead of session shard network
- The `NodeClient` needs the Docker network for bidirectional transport layer communication
- Keep `@pytest.mark.skipif(sys.platform in ('win32', 'cygwin', 'darwin'))` — transport layer requires native Linux Docker networking (container-to-host routing)
- **WSL2 limitation**: Tests won't run locally on WSL2 — transport port (40400) isn't host-mapped and Docker bridge routing doesn't work. Must run on native Linux / CI.

#### 4. Expose transport port in custom shard compose (if needed)

The custom shard compose generator in `conftest.py` may need to map the transport port (40400 internal) to a host port. Check whether `NodeClient` connects via container IP (works on native Linux) or via localhost (needs port mapping).

#### 5. Match Rust log format in assertions

Update `wait_for_log_match` regex patterns:
- Scala: `Recording invalid block {hash[:10]}... for InvalidBlockHash`
- Rust: `Recording invalid block {hash} for InvalidBlockHash` (full hash, no ellipsis, Debug format)

Verify exact format by checking `multi_parent_casper_impl.rs` line ~1066.

#### 6. Add to pyproject.toml and CI

- Add `test_slash.py` to `python_files` in `pyproject.toml`
- Add to CI workflow test matrix (both `build-test-and-deploy.yml` in f1r3node-rust and system-integration CI)
- Update `TEST_CASES.md` with slash test documentation

### Test Coverage Plan

#### Tests to Port (6 active from Scala)

| Test | Offense Type | Complexity |
|------|-------------|-----------|
| `test_slash_invalid_block_hash` | InvalidBlockHash | Low — tamper hash, re-sign |
| `test_slash_invalid_block_number` | InvalidBlockNumber | Low — set block number to 1000 |
| `test_slash_invalid_block_seq` | InvalidSequenceNumber | Low — set seq to 1000 |
| `test_slash_justification_not_correct` | InvalidFollows | Medium — needs extra validator key in bonds |
| `test_slash_GHOST_disobeyed` | InvalidParents | Medium — requires 3-block sequence |
| `test_node_working_right_after_slashing` | InvalidBlockHash | Low — extends invalid_block_hash test |

#### Skipped Test to Evaluate

| Test | Offense Type | Notes |
|------|-------------|-------|
| `test_slash_invalid_validator_approve_evil_block` | NeglectedEquivocation | Was skipped in Scala. Needs 3 validators. Tests Level 2 enforcement. Evaluate if it can work with current infrastructure. |

#### Tests NOT Currently Covered (potential additions)

These offense types have no integration test coverage:

- AdmissibleEquivocation
- DeployNotSigned
- InvalidRepeatDeploy
- InvalidShardId
- JustificationRegression
- InvalidTransaction
- InvalidBondsCache
- ContainsExpiredDeploy / ContainsTimeExpiredDeploy / ContainsFutureDeploy

Priority for new tests should be based on attack surface and production risk.

### Execution Order

1. Verify transport layer compatibility (send a valid block via `NodeClient`, confirm Rust node accepts it)
2. Port `test_slash_invalid_block_hash` first (simplest, validates full pipeline)
3. Port remaining 5 active tests
4. Evaluate and potentially enable `test_slash_invalid_validator_approve_evil_block`
5. Consider new tests for uncovered offense types based on priority

---

## Status — three tests on a live shard, judged against the current slashing rule

This plan is historical. The 6-test revival landed first, then an expansion phase added 13 more tests covering the H1–H5 / M1–M6 / B1 threat coverage gaps (19 total), each on its own heartbeat-off shard.

The node now slashes only equivocation: every other offence is judged against the receiving node's own state, so the block is rejected and its sender keeps its stake. The 19 tests are consolidated into four test functions (seven runs: one is parametrized over four shards) on a shard configured as production runs it — heartbeat on, the shard's fault-tolerance threshold, an epoch of 10 blocks, four validators of distinct stake and an observer — asserting what the network must agree on: the same verdict on every node, a slash finalized everywhere, and finalized stake and committee identical across nodes. See [test_slash.md](../integration-tests/test/docs/test_slash.md).

### Invariants at each epoch boundary (f1r3node-rust issue #1248)

The shard closes an epoch every 10 blocks. After each slash, the chain runs to the second epoch boundary above the lowest slashing block, and the observer finalizes that boundary. Then the suite checks three invariants:

1. **Committee.** No finalized block on a running node lists a validator with stake 0 in its bonds field. A node build without f1r3node-rust PR #1250 fails this check, because the PoS contract then puts slashed validators back in the active set at each boundary. Each node must check every block that the observer finalized in that range, by block hash.
2. **Slash once.** On the finalized chain, the offender's stake drops from its bond to 0 in one block, and the coop vault rises by the bond in that block. Nothing else changes either value. A slash that a later block issues again must move nothing.
3. **Reissue count.** For each evidence, the suite logs the number of finalized slash deploys, how many a DAG merge rejected, and how many have a slashing ancestor. It divides the last group into three classes. "After a merge rejection": the merge of the block's parents rejected the ancestor's slash, which needs a node build that logs the parents of the merge (f1r3node-rust PR #1250). "No rejection logged": no log line rejects the slash of one or more ancestors. "Unknown": a merge rejected each of those slashes, and no line has the block's parent set. A reissue passes only if both conditions are true. First, the offender has stake in the reissue block's own pre-state: its bond (PoS `getBonds`) plus its withdrawn stake in quarantine (PoS `getWithdrawers`), read on the block's `preStateHash`. The proposer slashes only a validator with stake in that state. Second, a `DagMerger rejected` line on one or more nodes has the slash of each slashing ancestor, because the specification permits a reissue only after a merge rejection. Stake 0, a failed read, or no logged rejection fails. The first recorded case, f1r3node-rust issue #1248 (run 47031955058), was a reissue that the specification permits. When a test with a reissue fails, the subprocess provider keeps the shard's data directories for the node team.

- `integration-tests/test/tests/custom/test_slash.py` — the four test functions
- `integration-tests/test/infra/slashing.py` — the epoch-boundary invariants and the reissue classification
- `SubprocessProvider.keep_data_of_next_shard` — keeps the data directories of a shard with a reissue
- `integration-tests/test/infra/p2p_client.py` — `NodeClient`, `p2p_protocol_client`, `generate_block_hash`, `slash_evidence`
- `Node.p2p_address()` / `.tls_certificate()` / `.p2p_reply_host` — implemented by each provider
- `integration-tests/test/infra/polling.py` — `wait_for_log_match`
- `integration-tests/test/docs/test_slash.md` — per-test docs

M7 (`test_slash_censoring_proposer_eventually_slashes`, T-37 / T-12PF) is deferred — the Rust binary has no runtime proposer-fairness detector and the threat model classifies T-12PF as a *boundary assumption* (per `slashing-traceability.md` finding 88 = `model_boundary`, "No source bug confirmed").

Implementation log: see `f1r3node-rust/docs/work-logs/` for the work-log entries that capture forge mechanics, post-state self-consistency analysis, and per-test debug iterations.
