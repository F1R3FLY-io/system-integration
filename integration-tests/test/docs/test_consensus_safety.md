# test_consensus_safety

## Purpose

Verifies critical consensus safety properties under validator failure, FTT boundary conditions, epoch transitions, and network divergence. These tests directly validate the behaviors described in `docs/consensus-configuration.md` under production-realistic conditions (heartbeat enabled, real FTT values).

Each test creates its own shard with specific FTT and bond configuration.

## Tests (5)

### test_validator_failure_recovery

**Config:** FTT=0.1, bonds 100/100/100, heartbeat, readonly
**Marker:** `@pytest.mark.allow_forbidden_patterns("RecordingInvalidBlock")`.

Kill V3 (stop its node, keeping its data and signing record), verify V1+V2 continue finalizing. With FTT=0.1, FT for 2/3 = 0.33 > 0.1 — finalization continues. Deploy on V1+V2 during failure, verify LFB advances by 3+ blocks. Verify FT >= 0.1 on finalized blocks. Start V3 again, deploy on all 3, verify all nodes (including readonly) converge with LFB spread <= 3. V3's first block after the restart is above every block of it the observer held before the stop and carries no `Recovery` statement (`infra/restore.assert_sequence_resumed`).

**What it proves:** A 3-validator network with FTT=0.1 survives one validator failure without halting finalization, and a validator restarted with its signing record continues its sequence.

### test_validator_failure_halts_finalization

**Config:** FTT=0.67, bonds 100/100/100, heartbeat, readonly
**Marker:** `@pytest.mark.allow_forbidden_patterns("RecordingInvalidBlock")`.

Stop V3, then deploy fresh blocks on V1+V2 and verify those specific blocks do NOT finalize. With FTT=0.67, FT for 2/3 = 0.33 which is NOT > 0.67. Then restore V3 from its peers without its data or signing record (`Node.wipe(keep_signing_record=False)`, `Node.start`). It cannot know which of its blocks it signed last, so it recovers first: V1 and V2 commit to the latest block of it they hold, and its first block carries a `Recovery` statement that recovered to that block. Finality needs V3's vote, so it resumes only through the recovery. Verify finalization resumes on all nodes and V3's recovery (`infra/restore.assert_sequence_resumed`).

`Node.stop()` returns once V3's process has exited, so the V1+V2 deploys land in blocks V3 had no chance to vote on.

After V3 has stopped, V1 submits `@"post-halt-v1"!(10)` and V2 submits `@"post-halt-v2"!(20)`. Each `deploy_string` call returns a deploy signature. The test polls `try_find_deploy(node, signature)` and records the returned `blockHash` as `post_v1_hash` or `post_v2_hash`. These hashes are generated at runtime, not fixed fixtures. The test logs their prefixes and polls both hashes with `is_finalized()` on V1 and V2 for `timeouts.custom(30)` seconds.

LFB advancement alone is not a failure. Pre-pause blocks can still finalize from votes already in flight. Only the selected post-pause blocks test this safety property.

**What it proves:** FTT=0.67 (production default) requires all 3 equal-stake validators. Once V3 is dead, new V1+V2-only blocks cannot finalize — the safety margin is enforced. A validator restored without its signing record recovers before it signs, and the recovery restores liveness.

### test_ftt_boundary_is_inclusive

**Config:** FTT=0.5, bonds 75/75/50, heartbeat, readonly

Kill V3 (50 stake). V1+V2 (150 stake) have FT = (150\*2 - 200) / 200 = 0.5. The comparison is inclusive >=, so 0.5 IS >= 0.5 and the post-pause blocks finalize on V1+V2 stake alone. Each (node, block) pair is polled independently so a partial result names which one never crossed. Restart V3, verify finalization continues.

The bond split exists to land FT EXACTLY on the threshold — the only point where >= and > disagree. `ft_decides_exact` evaluates `2*q*den >= S*(den+num)` and every production caller passes `strict=false` (four sites in `floor.rs`); the strict arm is reachable only from unit tests.

**What it proves:** FTT is the minimum tolerable margin, so meeting it exactly is sufficient to finalize. Finalization BELOW the threshold is a separate property, covered by `test_validator_failure_halts_finalization`.

### test_epoch_transition_under_heartbeat

**Config:** FTT=0.1, bonds 100/100, epoch-length=4, heartbeat, readonly, joiner wallet seeded

Bond VALIDATOR4 via `bond.rho` (stake 10,000,000 — dominant on purpose) during active heartbeat (not manual propose). Wait for the LFB to advance well past an epoch boundary, and assert V4 is in the active bonds map at the finalized tip (polled, riding out header-side activation lag). A block finalizes under the committee of its floor, so the LFB target can be reached before V4's stake counts, and V4, new to the chain, recovers before it signs its first block. So the test then waits for V4's first block and for V1 to finalize it: because V4 holds ~99.998% of stake, finality past that block proves the bond applied, activation fired, and the fresh joiner's heartbeat participates.

**What it proves:** Epoch-based validator activation works under production conditions (heartbeat, real FTT). The epoch transition doesn't stall finalization, and the activated joiner actually participates.

### test_merge_determinism_asymmetric_divergence

**Config:** FTT=0.1, bonds 60/20/15, heartbeat, readonly

Pause V1 (heaviest validator, 60 stake) for 30 seconds. V2+V3 produce independent blocks during pause. Unpause V1 — it receives diverged tips and must merge. Deploy on all validators to stimulate convergence. Verify all nodes (including readonly) agree on post-state hash for the LFB. Verify FT >= 0.1 on all validators. Verify LFB spread <= 3.

**What it proves:** With unequal stakes, the DAG merge and LCA computations produce identical results across all validators even when the heaviest validator has a different DAG view. Regression test for the InvalidBondsCache bug (Phase 1) and ConflictSetMerger (Phase 3).

## Key assertions

- **Recovery (FTT=0.1):** V1+V2 LFB advances by 3+ with V3 dead; FT >= 0.1; all nodes converge after restart; V3 continues its sequence without a recovery
- **Halt (FTT=0.67):** after V3 has stopped, the specific post-stop V1+V2 blocks remain non-finalized for 30s; finalization resumes once the restored V3 recovers to its latest block
- **Boundary (FTT=0.5):** each selected post-pause block finalizes on V1 and V2 because FT=0.5 meets the inclusive threshold.
- **Epoch:** LFB reaches target past epoch boundary; all nodes within 3 of target
- **Merge:** `assert_all_nodes_agree_on_block` on LFB; FT >= 0.1; spread <= 3

## Infrastructure used

- Per-test `Shard.create()` / `shard.destroy()` with custom configs
- `shard.add_joiner()` for epoch transition test
- `Node.stop()` / `Node.start(timeout)` / `Node.wipe(keep_signing_record)` for the failure tests, and `Node.pause()` / `Node.unpause()` for the others
- [`infra/restore.py`](../infra/restore.py) and the P2P client ([`infra/p2p_client.py`](../infra/p2p_client.py)) to read a restarted validator's first block and its statements
- `wait_for_lfb_at_least` / `lfb_number` ([`infra/polling.py`](../infra/polling.py)) for causal LFB-based waits; `try_find_deploy` + per-block `is_finalized()` polling for the steady-state safety assertion
- `assert_all_nodes_agree_on_block()` for post-state agreement
- `wait_for_block_visible()` / `wait_for_deploy_included()` for synchronization
- `check_node_logs_after_test` autouse fixture for fatal-log detection (panics + `FATAL_PATTERNS`; see [ARCHITECTURE.md § 7](ARCHITECTURE.md#7-log-scanning))
- Readonly node included in all tests for observer consistency verification

## Related

- [consensus-configuration.md](../../../docs/consensus-configuration.md) -- FTT values, finalization formula, configuration guide
- [test_asymmetric_bonds](test_asymmetric_bonds.md) -- FT monotonicity and agreement with unequal stakes
- [test_convergence](test_convergence.md) -- DAG divergence recovery (shared shard, different focus)
- [test_bonding_validators](test_bonding_validators.md) -- epoch-based activation with manual propose
