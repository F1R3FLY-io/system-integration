# test_slash

## Purpose

How a live shard judges and punishes misbehaving validators. Each test runs a shard as production does: heartbeat on, the shard's fault-tolerance threshold, an epoch of 10 blocks (`--epoch-length 10`, also on the joiner), four validators of stake 100/200/300/400 and a read-only observer. Misbehaviour is injected over the P2P transport with `infra/p2p_client.NodeClient`, as blocks signed with a validator's key and built from blocks that validator really produced.

Two offences are slashable. One is equivocation: two blocks one key signed at one sequence number, in any order and however late the second arrives. The other is a false recovery commitment: a block that commits, for a restored validator's recovery, to a block of that validator below one its own previous block cites. Every other offence is judged against the receiving node's own state, so the node rejects the block and its sender keeps its stake. A slash carries the signed commitments of the blocks it cites, each with the link to the previous block it names, so every node checks the evidence the same way, whatever it holds.

Each test checks the outcome the way the network must agree on it: every receiving node reaches the verdict, a slash finalizes on every node, finalized stake and the committee are identical everywhere, and the chain keeps finalizing.

Runs under the subprocess and Docker providers. Under Docker the nodes reply to the client through the network gateway, which works only with native Linux networking, so the suite skips on other hosts there. The client binds a port in 40900-40999 (`REPLY_PORTS`), and the host must accept TCP to those ports from the shard network. A firewall that rejects it (the stock OCI Ubuntu image does) makes every case fail with "did not deliver a handshake response". The OCI runners accept only that traffic (`ci/oci-runners/cloud-init-runner.yml.tmpl`). `slash-docker.yml` runs the suite under Docker on a GitHub-hosted Linux runner, whose firewall accepts it.

## Tests (7)

### `test_rejected_offences_do_not_punish` (4 shards)

v1 and v2 are attackers: they propose only when the test tells them to (`--heartbeat-disabled` on those two nodes). Each offence is the attacker's next block, built on its latest, with one thing wrong. It carries none of its latest block's statements: the node judges statements before it replays a block, so a committee handoff copied from the latest block would be the verdict instead of the offence. A sender that has signed a block at a sequence number cannot sign another there without equivocating, so each attacker commits one such offence per shard and then stays silent; v3 and v4 hold 70% of the stake and keep finalizing. The test is parametrized over four pairs of offences, one shard each. Each offence is sent to every other node, and every one of them must reach the verdict.

| Offence | Sender | Verdict |
|---------|--------|---------|
| declared hash does not match the content | v1 | refused on receipt without a log line (each judge's `block_integrity_rejected{reason="hash-mismatch"}` rises) |
| sequence number 1000 above the previous block's | v1 | `InvalidSequenceNumber` |
| block number not one above its parents' | v1 | `InvalidBlockNumber` |
| block built on v1's rejected block | v2 | held by block ingest until the rejected block arrives, so never admitted (each judge asks the test's P2P client for the rejected block, and no judge ever starts to validate the held block) |
| justification from an unbonded key | v1 | `InvalidFollows` |
| slash whose second block v1 never signed | v2 | `UnauthorizedSlashDeploy` |
| bonds field halves the sender's stake, in a real block v1 proposes while its peers are paused (v1 then stays paused) | v1 | `InvalidBondsCache` |
| slash citing two of v1's blocks at different sequence numbers | v2 | `UnauthorizedSlashDeploy` |
| block repeats its predecessor's deploy | v1 | `InvalidRepeatDeploy` |
| parents that do not derive its committed floor or state: v2's next block with its main parent replaced by that parent's own main parent | v2 | `InvalidParents` when the block justifies a later block of its parent's sender than the parent, which it judges from block metadata before replay; otherwise `InvalidFloor` when the new parents derive another floor or frontier than the block commits (the node checks the floor before it replays the block, and the frontier comes from the main parent), `InvalidRejectedDeploy` when the merge facts the block records no longer match its parents, or `InvalidTransaction` when its replay on those parents fails. Which applies depends on the chain's shape |

The node checks a block's bonds only after it replays the block (block summary, then checkpoint, then bonds cache). A block whose state hashes the test copied therefore fails replay first, as `InvalidTransaction`. So the bonds offence starts from a real block, and the test changes only its bonds field. v1 stays paused after it proposes, so its real block reaches no node; the other offence in that shard is judged without v1. The decision is recorded in f1r3node-rust `docs/casper/design/decision-ledger/09-slashing-authorization.md` (D-09).

Then: the chain keeps finalizing, no forged block and no slash finalizes, finalized stake and the committee are unchanged and identical on every node, and v3 and v4 still get blocks finalized.

### `test_equivocation_is_slashed_network_wide`

1. v1 moves on, then signs a sibling of its previous block and goes quiet; only v2 receives the sibling (`IgnorableEquivocation`).
2. v2 signs a sibling of its latest block and goes quiet; v3 first receives a block built on v2's sibling and holds it until the sibling arrives (v3 asks the test's P2P client for the sibling and does not start to validate the block), then receives the sibling (`AdmissibleEquivocation`) and only then validates the held block. The held block claims a random pre-state hash that no merge makes. The node checks a block's pre-state before its rejected deploys, so v3 always logs `Computed pre-state hash ... does not equal block's pre-state hash <forged[:10]>...` and then records the block as `InvalidTransaction`. The test waits for both lines on v3, and no running node finalizes the block. The test allows `InvalidTransaction` and `ComputedPreStateMismatch` in the log scan, and after the shard teardown it checks that every such line is on v3 and names the held block or its forged pre-state.
3. v3's next block slashes v1 again; v4 and the observer reject it (`UnauthorizedSlashDeploy`, v1 has no stake left) and it never finalizes. v3 then stays silent; v4 holds the stake that keeps finalizing.
4. v3 signs another next block. It cites the block of v4 before the one v3's latest block cites, and carries a new recovery commitment to v4 that names that earlier block. v4 and the observer refuse it, since it cites a lower block of v4 than v3's previous block did, and each logs `Keeping evidence of a false recovery commitment`: v3's previous block shows it held the later block. v4 then slashes v3 with that evidence, and the slash finalizes once, as in the steps above.

After each slash: it finalizes on every running node; finalized stake and the committee agree everywhere; every honest validator still gets blocks finalized. Honest proposers that see the evidence first may each slash in parallel blocks, and the merge keeps one. A block may slash again on top of a block that already did only under the reissue conditions in [Key assertions](#key-assertions).

### `test_twins_are_judged_alike_whichever_arrives_first`

Two nodes receive an equivocator's twins in opposite orders. The verdicts on the twins differ by node, and everything that follows from them must not.

v1 is the attacker and runs two nodes with one key: v1 and a joiner, `validator1-double`, with its heartbeat disabled. Once v1 has signed a block, the joiner starts from a copy of v1's signing record (`attach_joiner(..., signing_record_of=v1)`), as a second node of one validator would; without it, the joiner knows a restore dropped its key's latest blocks and holds its proposals until its peers commit to them. Each node proposes a block that carries its own deploy at the same sequence number, so the node makes both twins. A node learns of a block from an announcement and then asks the announcer for it. So the test pauses every node that holds a twin while it gives that twin to another node, and each node's order is exact:

1. Every node except v1 is paused. v1 proposes a block, the test fetches it, and v1 is paused for the rest of the test.
2. The second node runs and proposes the twin at the same sequence number. The test fetches it, and the second node is paused for the rest of the test.
3. v2 and v3 receive the proposed block, and v2 builds a block on it. Then v3 receives the twin (`IgnorableEquivocation`).
4. v2 and v3 are paused, and v4 receives the twin first.
5. Every node except v1 and the second node runs. v4 fetches v2's block and the proposed block, and records the proposed block as the equivocation (`AdmissibleEquivocation`).

Every running node finalizes v2's block and v1's proposed block. Every running node reports the deploy in v1's proposed block as `Finalized`. The nodes slash v1 once and agree on finalized stake and committee membership.

### `test_uneven_proposing_is_not_punished` (3 shards)

v2 stays silent for 40 blocks while the others propose, then returns. The test is parametrized over how v2 is absent:

| Absence | What v2's node does |
|---------|---------------------|
| `paused` | paused, then resumed |
| `restored-with-record` | stopped, its data wiped, started again with its signing record; it restores from its peers |
| `restored-without-record` | stopped, its data and its signing record wiped, started again; it restores from its peers |

A restored v2 is stopped only once the observer holds a block of it, so it has signed before the stop.

Nobody is slashed, stake and the committee are unchanged on every node, and v2 gets blocks finalized again. A restored v2's first block is above every block of it that the observer held before the stop (`infra/restore.assert_sequence_resumed`). It carries a `Recovery` statement only without its record, and then the statement recovered to v2's latest block, which its peers held.

## Key assertions

- **Verdict:** each receiving node logs `Recording invalid block <hash[:10]>... for <Variant>.` A hash mismatch has no log line, so the test reads `block_integrity_rejected` from the node's `/metrics` (`infra/metrics.metric_value`). A block held until a block it cites arrives has no log line either. The node asks its peers for the missing block, so the test waits for each judge to ask its P2P client for that hash. Only the injected block cites the missing block, so the request ties the verdict to the injected block. The test also checks that the node does not log `Block <hash[:10]>... processing started.` for the held block until its dependency arrives.
- **Finalized slash:** slashes are read from blocks every node has finalized (`slash_evidence`), keyed by the hashes of the two blocks an equivocation's evidence names, or of the one block a false commitment's evidence names, which pyf1r3fly recomputes from the commitments. A block that slashes the same pair of blocks twice fails the test. A slash on top of a block that already slashed that pair fails the test unless both reissue conditions below are true.
- **Stake:** read from the finalized state (`readonly.pos.get_bonds()`). A block's `bonds` field is the committee at its finalized floor and does not show its own slash.
- **Committee:** the bonds field of a block every node has finalized, identical on every node.
- **Epoch boundaries:** after each slash, the chain runs to the second epoch boundary above the lowest slashing block. The epoch length comes from the node (`GET /api/epoch`). The suite also waits until the observer finalizes that boundary, so the checked heights always include it. Then:
  - no finalized block on a running node lists a validator with stake 0 in its bonds field (`infra/slashing.zero_stake_members`). This fails on a node build without f1r3node-rust PR #1250. Each node must check every block that the observer finalized from the slash height to its LFB. The check compares block hashes, because one height can hold more than one finalized block. A missing block is a failure, so a node cannot pass with blocks it did not check;
  - on the finalized chain, read down the main parents, the offender's stake drops from its bond to 0 in one block, and the coop vault balance rises by the bond in that block. Nothing else changes either value (`infra/slashing.moved_once`);
  - the suite logs the reissue data for the evidence (`infra/slashing.classify_reissues`): the number of finalized slash deploys, how many a DAG merge rejected, and how many have a slashing ancestor. The node logs `DagMerger rejected <N> slashes: <h8>, ...`. A node build with f1r3node-rust PR #1250 also logs the parents of the merge: `DagMerger rejected <N> slashes (parents [<p8>, ...], base <b8>): <h8>, ...`. A slash deploy's id starts with the hash of the block that carries it, so each `<h8>` is that block's hash prefix (`infra/slashing.merge_rejections`). A block's pre-state is the merge of its parents. A slash on a slashing ancestor counts as:
    - "after a merge rejection" when a line with the block's parent set rejects the slash of each ancestor;
    - "no rejection logged" when no log line rejects the slash of one or more ancestors;
    - "unknown" in the other cases: a merge rejected the slash of each ancestor, and no line has the block's parent set.

    These classes are report data. The merge can use a base other than the main parent, a merge can depend on the block's snapshot, and a cached merge logs nothing, so a line with the block's parent set is not necessary. The data also gives the number of merge rejections on each node;
  - a slash on a slashing ancestor passes only if both conditions are true (`infra/slashing.assert_reissues_allowed`):
    1. **Stake in the block's pre-state** (`infra/slashing.pre_state_stake`). The suite reads PoS `getBonds` and `getWithdrawers` with exploratory deploys on the block's `preStateHash`. This is the state that the block's deploys ran on and that the proposer's slash filter used. The stake is the offender's bond plus its withdrawn stake that is still in quarantine, the same sum that the node's slash filter uses. The proposer slashes a validator only if this stake is above 0.
       - stake above 0: the merge that made the pre-state did not keep the earlier slash;
       - stake 0: the slash had taken effect, and the test fails;
       - a read that fails: the test fails with the error.
    2. **A merge rejection of each earlier slash** (`infra/slashing.rejected_slashes`). The specification permits a reissue only after a merge rejected the earlier slash. The slash of each slashing ancestor must be in a `DagMerger rejected` line on one or more nodes. A line on any node with any parents is sufficient: a cached merge logs nothing, but the line was written when the merge first ran. With no such line, the effect of a finalized slash was lost without a rejection, and the test fails with "reissue without a merge rejection". If a node's log cannot be read and no readable log has the rejection, the test fails and names that log.

    Block-store GC can delete a block that is about 35 blocks below the finalized floor. The suite therefore scans for reissues and reads each pre-state right after the slash finalizes, before it waits for 10 more blocks. It scans again at the end for later reissues. That scan reads again each pre-state whose first read failed, and keeps each stake that it already has (`infra/slashing.record_pre_state_stakes`). If the last scan fails, the suite uses the reissues and stakes from the first scan, and the report says so. If no scan succeeded, the test fails.

    A failure message carries the pre-state stakes and the reissue data. If an invariant also fails, the invariant failure stays the reported failure;
  - when a scan finds a slash on a slashing ancestor, the suite asks at once to keep the shard's data. This includes the scan made right after the slash finalizes. If the test then passes, the suite withdraws the request, so only a failed test keeps the data. At teardown the subprocess provider moves each data directory next to the archived logs (`<archive>/shard<N>/<node>-data`) and logs the path. If one move fails, the provider logs the failure, leaves that directory in place, and continues with the other nodes.
- **Hash:** every fetched block must hash with pyf1r3fly's `gen_block_hash_from_block` to its own `blockHash`.
- **Forensics:** a failure carries every node's LFB, whether the chain is advancing, and the forbidden log patterns each node hit.

## Infrastructure used

- `infra/p2p_client.py`: `NodeClient` handshakes for the node's network and chain identity, fetches blocks, pushes forged ones and waits for a node to request a block. It fails at once when a node refuses a message instead of acknowledging it. `slash_evidence` lists the block hashes each of a block's slashes proves. `require_p2p_reply_path` skips the test where nodes cannot dial the client back.
- pyf1r3fly with the node's block hash scheme v4 and linked slash evidence (`crypto.equivocation_slash`). The suite fails at once with an older pyf1r3fly.
- `infra/restore.py`: a validator's blocks on the observer, and the check that its sequence resumed after a restart or restore. `Node.stop()`, `Node.start(timeout)` and `Node.wipe(keep_signing_record)`, implemented by each provider.
- `Shard.attach_joiner(..., signing_record_of=node)` starts a joiner from a copy of another node's signing record.
- `Node.p2p_address()`, `Node.tls_certificate()`, `Node.p2p_reply_host`, implemented by each provider.
- `ShardConfig.extra_wallets` funds validator 4's vault, which the default genesis wallets leave empty.
- `@pytest.mark.allow_forbidden_patterns(...)` per test, allowing the log patterns its forgeries provoke. The scan cannot limit a pattern to one node or block, so `test_equivocation_is_slashed_network_wide` checks in the test that its allowed patterns occur only for its forged block. This check reads the logs that the shard teardown keeps for the log scan, so it does not read a running node's log a second time. A running node can rotate its log during a read, so the Docker provider reads a log again, with longer pauses, until the list of log files does not change.

## Related

- [slashing-test-plan.md](../../../docs/slashing-test-plan.md): the original plan and its coverage mapping
- [slashing-mechanism.md](../../../docs/slashing-mechanism.md): protocol-level slashing design
