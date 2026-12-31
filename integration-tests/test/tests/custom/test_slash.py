"""How a live shard judges and punishes misbehaving validators.

Each test runs a shard as it runs in production: heartbeat on, the shard's
fault-tolerance threshold, four validators of distinct stake and a read-only
observer. Misbehaviour is injected over the P2P transport as blocks signed
with a validator's key, built from blocks that validator really produced.

Only equivocation is slashable: two blocks one key signed at one sequence
number. Every other offence is judged against the receiving node's own state,
so the block is rejected and its sender keeps its stake. Each test checks the
outcome the way the network must agree on it: every receiving node reaches
the verdict, a slash finalizes on every node, finalized stake and the
committee are identical everywhere, and the chain keeps finalizing.
"""

from __future__ import annotations

import logging
import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple, Union

import pytest
from f1r3fly import crypto, token_amount
from f1r3fly.crypto import PrivateKey, gen_block_hash_from_block
from f1r3fly.par import par_as_string
from f1r3fly.pb.CasperMessage_pb2 import BlockMessageProto as BlockMessage
from f1r3fly.pb.CasperMessage_pb2 import JustificationProto as Justification
from f1r3fly.pb.CasperMessage_pb2 import (
    ProcessedSystemDeployProto,
    RecoveryCommitmentProto,
    SlashSystemDeployDataProto,
    StatementProto,
    SystemDeployDataProto,
)
from f1r3fly.pb.routing_pb2 import Header
from f1r3fly.util import create_deploy_data

from ...infra.assertions import (
    assert_block_finalized_on_all_nodes,
    assert_bonds_map_consistent_across_nodes,
    assert_chain_advances,
    assert_deploy_block_finalized_on_all_nodes,
    collect_forensics,
    common_finalized_anchor,
    resolve_deploy_verdicts,
)
from ...infra.config import ShardConfig
from ...infra.keys import VALIDATOR1_ID, VALIDATOR2_ID, VALIDATOR3_ID, VALIDATOR4_ID
from ...infra.log_events import FORBIDDEN_PATTERNS
from ...infra.metrics import metric_value
from ...infra.node import Node
from ...infra.p2p_client import (
    NodeClient,
    generate_block_hash,
    p2p_protocol_client,
    require_p2p_reply_path,
    slash_evidence,
)
from ...infra.polling import poll_until, wait_for_block_visible, wait_for_log_match
from ...infra.restore import assert_sequence_resumed, blocks_of
from ...infra.shard import Shard
from ...infra.slashing import (
    assert_reissues_allowed,
    block_dependencies,
    classify_reissues,
    epoch_boundaries,
    latest_by_sender,
    merge_rejections,
    moved_once,
    read_limit,
    record_pre_state_stakes,
    rejected_slashes,
    zero_stake_members,
)
from ...infra.types import ValidatorIdentity

pytestmark = pytest.mark.xdist_group("custom")

_BONDS = [(VALIDATOR1_ID, 100), (VALIDATOR2_ID, 200), (VALIDATOR3_ID, 300), (VALIDATOR4_ID, 400)]
_GENESIS_BONDS = {identity.public_hex: stake for identity, stake in _BONDS}
# The default genesis wallets fund validators 1-3 only; every validator here
# signs its own deploys.
_EXTRA_WALLETS = [
    (VALIDATOR4_ID.private_key().get_public_key().get_vault_address(), 50_000_000_000_000_000)
]

_HELLO = "new x in { x!(1) }"

_EPOCH_LENGTH = {"--epoch-length": "10"}

_REISSUES_SEEN: List[str] = []

# The node's refusal while its validator waits for peers to commit to its
# recovery.
_RECOVERING = "a restore dropped this key's latest blocks"

Evidence = Tuple[bytes, ...]


@contextmanager
def _live_shard(
    provider, timeouts, label: str, attackers: Sequence[str] = ()
) -> Iterator[Tuple[Shard, NodeClient]]:
    """A production-configured shard and a P2P client; a failure carries the
    shard's state at that moment.

    An attacker validator (named by role) proposes only when the test tells
    it to, so a block it is about to forge from is still its latest.
    """
    require_p2p_reply_path(provider)
    if (
        not hasattr(crypto, "equivocation_slash")
        or not hasattr(crypto, "commitment_hash")
        or "chainId" not in Header.DESCRIPTOR.fields_by_name
        or not {"first", "second", "firstLink", "secondLink"}
        <= set(SlashSystemDeployDataProto.DESCRIPTOR.fields_by_name.keys())
    ):
        pytest.fail("The slashing suite requires a pyf1r3fly build with linked slash evidence")
    config = ShardConfig(
        bonds=_BONDS,
        heartbeat=True,
        include_readonly=True,
        extra_wallets=_EXTRA_WALLETS,
        global_cli_options=dict(_EPOCH_LENGTH),
        per_node_cli_options={role: {"--heartbeat-disabled": ""} for role in attackers},
    )
    shard = Shard.create(provider, config, timeouts)
    try:
        with p2p_protocol_client(shard.boot.p2p_reply_host, float(timeouts.command)) as client:
            try:
                yield shard, client
            except Exception as exc:
                try:
                    forensics = collect_forensics(shard.all_nodes, label=label)
                except Exception as probe_exc:  # noqa: BLE001 — never mask the failure
                    forensics = f"(forensics unavailable: {type(probe_exc).__name__}: {probe_exc})"
                raise AssertionError(f"{exc}\n{forensics}") from exc
    finally:
        keep_data = getattr(provider, "keep_data_of_next_shard", None)
        if _REISSUES_SEEN and keep_data is not None:
            keep_data(f"{label}: " + "; ".join(_REISSUES_SEEN))
        _REISSUES_SEEN.clear()
        shard.destroy()


class _Paused:
    """The nodes a test has paused. A test resumes only these, because
    Docker refuses to unpause a container that is running."""

    def __init__(self) -> None:
        self._nodes: List[Node] = []

    def pause(self, *nodes: Node) -> None:
        for node in nodes:
            if node not in self._nodes:
                node.pause()
                self._nodes.append(node)

    def resume(self, *nodes: Node) -> None:
        for node in nodes:
            if node in self._nodes:
                node.unpause()
                self._nodes.remove(node)

    def resume_all(self) -> None:
        self.resume(*list(self._nodes))

    def __contains__(self, node: object) -> bool:
        return node in self._nodes


# ── Blocks ─────────────────────────────────────────────────────────────────


def _fetch(client: NodeClient, block_hash: str, node: Node) -> BlockMessage:
    block = client.block_request(block_hash, node)
    assert gen_block_hash_from_block(block) == block.blockHash, (
        "pyf1r3fly's block hash diverged from the node's"
    )
    return block


def _attacker_block(client: NodeClient, node: Node, identity, nodes: Sequence[Node], timeouts):
    """A block the attacker ``identity`` proposes with a fresh deploy, finalized
    on every node in ``nodes``: its latest block until it proposes again.

    An attacker whose node joined after the chain moved past genesis restored
    a later block with an empty signing record, so it recovers first: it is
    held until its peers commit, and that block is its recovery."""
    from f1r3fly.client import F1r3flyClientException

    node.deploy_string(_HELLO, identity.private_key())

    def _proposed():
        try:
            return node.propose()
        except F1r3flyClientException as exc:
            if _RECOVERING in str(exc):
                return None
            raise

    block_hash = poll_until(
        _proposed,
        timeout=timeouts.finalization * 5,
        interval=timeouts.poll_interval,
        description=f"{identity.name} proposes once its peers commit to its recovery",
    )
    for peer in nodes:
        wait_for_block_visible(peer, block_hash, timeouts.finalization)
    assert_block_finalized_on_all_nodes(nodes, block_hash, timeout=timeouts.finalization * 5)
    return _fetch(client, block_hash, node)


def _silence(
    client: NodeClient,
    paused: _Paused,
    node: Node,
    identity,
    ro: Node,
    running,
    timeouts,
    min_seq=0,
):
    """Pause ``identity``'s node once it has a block at ``min_seq`` or above,
    and return its latest block once every running node holds it.

    The other validators go on proposing while the node is paused, so the
    search after the pause reads every height that the observer holds, and
    not only the most recent heights. A later block of a validator can be at
    a lower height than an earlier one, so the search starts at height 0."""

    def _recent():
        own = [b for b in ro.get_blocks(10) if b.sender == identity.public_hex]
        return max(own, key=lambda b: b.seqNum) if own else None

    found = poll_until(
        predicate=lambda: (lambda b: b if b and b.seqNum >= min_seq else None)(_recent()),
        timeout=timeouts.finalization * 5,
        interval=timeouts.poll_interval,
        description=f"{identity.name} at sequence number {min_seq}",
    )
    paused.pause(node)
    time.sleep(timeouts.blocks(2))

    def _latest():
        tip = max((b.blockNumber for b in ro.get_blocks(1)), default=found.blockNumber)
        return latest_by_sender(ro.get_blocks_by_heights, identity.public_hex, 0, tip, _HEIGHT_PAGE)

    latest = poll_until(
        predicate=_latest,
        timeout=timeouts.finalization,
        interval=timeouts.poll_interval,
        description=f"{identity.name}'s latest block on the observer",
    )
    for peer in running:
        wait_for_block_visible(peer, latest.blockHash, timeouts.finalization)
    return _fetch(client, latest.blockHash, ro)


def _copy(block: BlockMessage) -> BlockMessage:
    forged = BlockMessage()
    forged.CopyFrom(block)
    return forged


def _silence_above(
    client: NodeClient,
    paused: _Paused,
    node: Node,
    identity,
    ro: Node,
    running,
    timeouts,
    height: int,
):
    """Silence ``identity``'s node as ``_silence`` does, once its latest block's
    previous block is at ``height`` or above, and return both blocks. A node
    drops a block it did not ask for below the block it started from, and a
    validator that missed the genesis ceremony starts from a later block; it
    never finalizes below that block, so its finalized height bounds it. A
    validator's later block can stand lower than its earlier one, so the
    previous block is checked, and the node resumed and silenced again until
    it is high enough."""
    min_seq = 2
    while True:
        latest = _silence(client, paused, node, identity, ro, running, timeouts, min_seq=min_seq)
        earlier = _fetch(client, _own_justification(latest).latestBlockHash.hex(), ro)
        if earlier.body.state.blockNumber >= height:
            return latest, earlier
        paused.resume(node)
        min_seq = latest.seqNum + 1


def _own_justification(block: BlockMessage) -> Justification:
    return next(j for j in block.justifications if j.validator == block.sender)


def _sort_justifications(block: BlockMessage) -> None:
    ordered = sorted(block.justifications, key=lambda j: j.validator)
    del block.justifications[:]
    block.justifications.extend(ordered)


_nonce = iter(range(1_000, 1_000_000))


def _next_block(latest: BlockMessage, sender) -> BlockMessage:
    """``sender``'s next block after ``latest``, its latest block: one sequence
    number on, built on ``latest`` alone, with a deploy no block carries. Once
    sent, the sender cannot sign another block at that sequence number without
    equivocating.

    It carries none of ``latest``'s statements: the node judges statements
    before it replays a block, so a committee handoff copied from ``latest``
    would be the verdict instead of the offence the test sends. A block need
    not carry a handoff its floor calls for."""
    block = _copy(latest)
    del block.body.statements[:]
    block.seqNum = latest.seqNum + 1
    block.body.state.blockNumber = latest.body.state.blockNumber + 1
    block.header.ClearField("parentsHashList")
    block.header.parentsHashList.append(latest.blockHash)
    _own_justification(block).latestBlockHash = latest.blockHash
    block.header.timestamp = int(time.time() * 1000)
    del block.body.deploys[:]
    deploy = block.body.deploys.add()
    deploy.deploy.CopyFrom(
        create_deploy_data(sender.private_key(), _HELLO, next(_nonce), 1000000, shard_id="root")
    )
    deploy.cost.SetInParent()
    return block


def _seal(block: BlockMessage, identity) -> bytes:
    """Re-hash ``block`` and sign it as ``identity``; returns the new hash."""
    block_hash = gen_block_hash_from_block(block)
    block.blockHash = block_hash
    block.sig = identity.private_key().sign_block_hash(block_hash)
    return block_hash


def _evidence(a: BlockMessage, b: BlockMessage) -> Evidence:
    first, second = sorted((a.blockHash, b.blockHash))
    return first, second


def _slash_deploy(a: BlockMessage, b: BlockMessage, issuer) -> ProcessedSystemDeployProto:
    """A slash whose evidence is the commitments of ``a`` and ``b``, ordered by
    the hash each commits to, each with the previous block it names."""
    return ProcessedSystemDeployProto(
        systemDeploy=SystemDeployDataProto(
            slashSystemDeploy=crypto.equivocation_slash(a, b, bytes.fromhex(issuer.public_hex))
        ),
    )


_KEPT_LIE = re.compile(r"Keeping evidence of a false recovery commitment")


def _false_commitment(client: NodeClient, ro: Node, latest: BlockMessage) -> BlockMessage:
    """v3's next block after ``latest``, its latest block, citing v4's block
    before the one ``latest`` cites and carrying a new recovery commitment to
    v4 that names it. ``latest`` shows v3 held the later block, so the
    commitment is false. The node refuses the block for citing a lower block
    of v4 than v3's previous block did."""
    target = bytes.fromhex(VALIDATOR4_ID.public_hex)
    later = _fetch(
        client,
        next(j for j in latest.justifications if j.validator == target).latestBlockHash.hex(),
        ro,
    )
    earlier = _fetch(client, _own_justification(later).latestBlockHash.hex(), ro)
    assert earlier.sender == target and earlier.seqNum == later.seqNum - 1
    block = _next_block(latest, VALIDATOR3_ID)
    cited = next(j for j in block.justifications if j.validator == target)
    cited.latestBlockHash = earlier.blockHash
    epoch_length = int(ro.api_get("/epoch")["epochLength"])
    block.body.statements.append(
        StatementProto(
            recoveryCommitment=RecoveryCommitmentProto(
                target=target,
                recoveryId=os.urandom(32),
                latestHash=earlier.blockHash,
                latestSeq=earlier.seqNum,
                sinceEpoch=block.body.state.blockNumber // epoch_length,
            )
        )
    )
    return block


def _equivocate(
    client: NodeClient, paused: _Paused, node: Node, identity, ro: Node, running, timeouts
):
    """Silence ``identity``'s node after its latest block and return that block
    and a sibling of it the validator signed: an equivocator that signs twice
    and goes quiet."""
    latest = _silence(client, paused, node, identity, ro, running, timeouts)
    sibling = _copy(latest)
    sibling.extraBytes = sibling.extraBytes + b"\x00"
    _seal(sibling, identity)
    return latest, sibling


# ── Verdicts ───────────────────────────────────────────────────────────────


def _recorded(block_hash: bytes, verdict: str) -> re.Pattern:
    return re.compile(
        rf"Recording invalid block {block_hash.hex()[:10]}\.\.\. for (?:{verdict})[.,]"
    )


def _processing(block_hash: bytes) -> re.Pattern:
    """The line a node logs when it starts to validate ``block_hash``. A block
    held for a missing dependency is not validated until the dependency
    arrives."""
    return re.compile(rf"Block {block_hash.hex()[:10]}\.\.\. processing started\.")


def _assert_never_processed(nodes: Sequence[Node], block_hash: bytes) -> None:
    pattern = _processing(block_hash)
    for node in nodes:
        assert not pattern.search(node.logs()), (
            f"{node.name} validated {block_hash.hex()[:10]}, a block it should still hold"
        )


def _hash_mismatches(node: Node) -> float:
    """Blocks ``node`` refused on receipt because their hash did not match
    their content. The node records no log line for these."""
    return metric_value(node, "block_integrity_rejected", {"reason": "hash-mismatch"})


def _inject_held(
    client: NodeClient, block: BlockMessage, receivers, dependency: bytes, timeouts
) -> None:
    """Send ``block`` to every receiver and wait for each to ask for
    ``dependency``, a block that only ``block`` cites. A node holds a block
    whose dependency it lacks and asks its peers for that dependency, and it
    records no log line for the block. The request names the dependency's
    hash, so it shows that the node holds this block and did not drop it."""
    for node in receivers:
        client.send_block(block, node)
    for node in receivers:
        client.await_block_request(dependency, node, timeouts.command)


def _inject(client: NodeClient, block: BlockMessage, receivers, verdict: re.Pattern, timeouts):
    """Send ``block`` to every receiver and wait for each to reach ``verdict``."""
    for node in receivers:
        client.send_block(block, node)
    for node in receivers:
        wait_for_log_match(node, verdict, timeouts.command)


def _inject_counted(
    client: NodeClient,
    block: BlockMessage,
    receivers,
    count: Callable[[Node], float],
    what: str,
    timeouts,
) -> None:
    """Send ``block`` to every receiver and wait for each one's ``count`` to
    rise, for a verdict the node does not log."""
    before = {node.name: count(node) for node in receivers}
    for node in receivers:
        client.send_block(block, node)
    for node in receivers:
        poll_until(
            predicate=lambda node=node: True if count(node) > before[node.name] else None,
            timeout=timeouts.command,
            interval=timeouts.poll_interval,
            description=f"{node.name} {what}",
        )


def _pre_state_mismatch(pre_state: bytes) -> re.Pattern:
    """The line a node logs when the pre-state it computed for a block is not
    the block's ``pre_state``. The node logs it before the verdict."""
    return re.compile(
        rf"Computed pre-state hash \S+ does not equal block's pre-state hash "
        rf"{pre_state.hex()[:10]}\.\.\."
    )


def _assert_rejections_only_of(
    provider, names: Sequence[str], judge: str, block_hash: bytes, pre_state: bytes
) -> None:
    """The test allows ``InvalidTransaction`` and ``ComputedPreStateMismatch``
    in the log scan for one forged block. Every such line must be on
    ``judge`` and name that block or its forged pre-state.

    The check reads the logs that the shard teardown keeps for the log scan,
    so it does not read the log of a running node a second time."""
    snapshots = {s.name: s for s in provider.retired_log_snapshots if s.name in names}
    missing = sorted(set(names) - set(snapshots))
    assert not missing, f"No teardown log of {missing}"
    unread = [f"{s.name}: {s.read_error}" for s in snapshots.values() if s.read_error]
    assert not unread, f"Could not read the teardown logs: {unread}"
    invalid = FORBIDDEN_PATTERNS["InvalidTransaction"]
    mismatch = FORBIDDEN_PATTERNS["ComputedPreStateMismatch"]
    hashes = (block_hash.hex()[:10], pre_state.hex()[:10])
    other = []
    for name in names:
        for line in snapshots[name].log_text.splitlines():
            if not (invalid.search(line) or mismatch.search(line)):
                continue
            if name != judge or not any(h in line for h in hashes):
                other.append(f"{name}: {line[:250]}")
    assert not other, (
        f"InvalidTransaction or a pre-state mismatch other than the rejection of "
        f"{hashes[0]} on {judge}: {other[:5]}"
    )


def _assert_never_finalized(nodes: Sequence[Node], block_hash: bytes) -> None:
    """A node answers ``False`` for a block it does not hold; any error is a
    failure, not an answer."""
    for node in nodes:
        assert not node.is_finalized(block_hash.hex()), (
            f"{node.name} finalized forged block {block_hash.hex()[:10]}"
        )


# ── Finalized state ────────────────────────────────────────────────────────

# Below the node's default max-blocks-limit (100), which clamps a height range.
_HEIGHT_PAGE = 50


def _finalized_slashes(client: NodeClient, ro: Node, since: int) -> Dict[Evidence, List[str]]:
    """Every slash in a block finalized above height ``since``, by the pair of
    blocks its evidence names. Reads every height up to the last finalized
    block, in pages the node does not clamp, and fails if a height is
    missing."""
    lfb = ro.last_finalized_block().blockInfo.blockNumber
    slashes: Dict[Evidence, List[str]] = {}
    for low in range(since + 1, lfb + 1, _HEIGHT_PAGE):
        high = min(low + _HEIGHT_PAGE - 1, lfb)
        infos = ro.get_blocks_by_heights(low, high)
        missing = set(range(low, high + 1)) - {info.blockNumber for info in infos}
        assert not missing, f"the observer served no block at heights {sorted(missing)}"
        for info in infos:
            if not ro.is_finalized(info.blockHash):
                continue
            evidences = slash_evidence(_fetch(client, info.blockHash, ro))
            pairs = [tuple(sorted(evidence)) for evidence in evidences]
            repeated = {pair for pair in pairs if pairs.count(pair) > 1}
            assert not repeated, (
                f"block {info.blockHash[:10]} slashes the same blocks more than once: {repeated}"
            )
            for evidence in evidences:
                slashes.setdefault(evidence, []).append(info.blockHash)
    return slashes


def _staked(bonds: Dict[str, int]) -> Dict[str, int]:
    return {key: stake for key, stake in bonds.items() if stake > 0}


def _await_finalized_stake(ro: Node, expected: Dict[str, int], timeouts, label: str) -> None:
    """Finalized stake equals ``expected``. A slashed validator's bond is 0 on
    node ``dev`` and absent after f1r3node-rust PR #1118, so the check
    ignores zero-stake entries."""
    poll_until(
        predicate=lambda: True if _staked(ro.pos.get_bonds()) == _staked(expected) else None,
        timeout=timeouts.finalization * 5,
        interval=timeouts.poll_interval,
        description=f"finalized stake {label}",
    )


def _assert_committee_agreed(nodes: Sequence[Node], expected: Dict[str, int], timeouts) -> None:
    """The committee recorded in a block every node finalized converges to
    ``expected``, identically on every node. A block's bonds omit validators
    without stake."""

    def _agreed():
        anchor = common_finalized_anchor(nodes, timeouts.finalization)
        assert_bonds_map_consistent_across_nodes(nodes, anchor, expected)
        return True

    poll_until(
        predicate=_agreed,
        timeout=timeouts.finalization * 5,
        interval=timeouts.poll_interval,
        description=f"committee {expected} on every node",
    )


def _assert_validators_live(validators, nodes: Sequence[Node], timeouts) -> None:
    """Every listed validator still gets a block finalized on every node."""
    for node, identity in validators:
        deploy_id = node.deploy_string(_HELLO, identity.private_key())
        assert_deploy_block_finalized_on_all_nodes(
            node, deploy_id, nodes, timeouts.finalization * 5
        )


def _assert_slashed_once_everywhere(
    client: NodeClient,
    ro: Node,
    nodes: Sequence[Node],
    offender,
    evidence: Evidence,
    expected_stake: Dict[str, int],
    since: int,
    timeouts,
) -> None:
    """The offender's slash finalizes on every node and takes effect once;
    finalized stake and the committee then agree everywhere.

    Honest proposers that each see the evidence first slash in parallel
    blocks, and the merge keeps one. A block may slash again on top of a
    block that already did only if the offender still has stake in the
    block's pre-state and a merge rejected the earlier slash."""
    blocks = poll_until(
        predicate=lambda: _finalized_slashes(client, ro, since).get(evidence),
        timeout=timeouts.finalization * 5,
        interval=timeouts.poll_interval,
        description=f"a finalized block slashing {offender.name}",
    )
    for block_hash in blocks:
        assert_block_finalized_on_all_nodes(nodes, block_hash, timeout=timeouts.finalization * 5)
    _await_finalized_stake(ro, expected_stake, timeouts, f"after slashing {offender.name}")
    _assert_committee_agreed(nodes, _staked(expected_stake), timeouts)
    pre_state_stakes: Dict[str, Union[int, str]] = {}
    noted: List[str] = []
    early: Optional[List[Tuple[str, Tuple[str, ...]]]] = None
    try:
        early = _reissues(client, ro, evidence, since)
        _note_reissues(offender, early, noted)
        record_pre_state_stakes(ro.pos.client, offender.public_hex, early, pre_state_stakes)
        if pre_state_stakes:
            logging.info(
                "%s stake in the pre-state of each reissue: %s",
                offender.name,
                _short(pre_state_stakes),
            )
    except Exception as exc:
        logging.warning("early reissue scan for %s failed: %s", offender.name, exc)
    settled = assert_chain_advances(
        nodes,
        ro.last_finalized_block().blockInfo.blockNumber + 10,
        timeouts.blocks(30),
        label=f"after slashing {offender.name}",
    )
    failure: Optional[AssertionError] = None
    try:
        _assert_epoch_invariants(client, ro, nodes, offender, blocks, timeouts)
    except AssertionError as exc:
        failure = exc
    reissues: List[Tuple[str, Tuple[str, ...]]] = early or []
    scan_error: Optional[Exception] = None
    try:
        reissues = _reissues(client, ro, evidence, since)
        _note_reissues(offender, reissues, noted)
    except Exception as exc:
        scan_error = exc
    record_pre_state_stakes(ro.pos.client, offender.public_hex, reissues, pre_state_stakes)
    rejections: Dict[str, list] = {}
    unread_logs: List[str] = []
    for node in nodes:
        try:
            rejections[node.name] = merge_rejections(node.iter_log_lines())
        except Exception as exc:
            unread_logs.append(f"{node.name}: {type(exc).__name__}: {exc}")
    logged = [r for rs in rejections.values() for r in rs]
    data = (
        f"merge rejections per node "
        f"{dict((name, len(rs)) for name, rs in rejections.items())}; unread logs {unread_logs}"
    )
    try:
        parents = {
            block_hash: [p.hex() for p in _fetch(client, block_hash, ro).header.parentsHashList]
            for block_hash, ancestors in reissues
            if ancestors
        }
        data = f"{classify_reissues(reissues, parents, logged).summary()}; {data}"
    except Exception as exc:
        data = f"reissue classes unavailable: {type(exc).__name__}: {exc}; {data}"
    report = (
        f"reissue data for {offender.name}: offender stake in the pre-state "
        f"{_short(pre_state_stakes)}; {data}"
    )
    if scan_error is not None:
        report += (
            f"; the last reissue scan failed ({type(scan_error).__name__}: {scan_error}), "
            f"so the data is from the scan made right after the slash finalized"
        )
    logging.info(report)
    if failure is not None:
        raise AssertionError(f"{failure}; {report}") from failure
    if scan_error is not None and early is None:
        raise AssertionError(f"no reissue scan succeeded; {report}") from scan_error
    on_top = [f"{h[:10]} on top of {[a[:10] for a in on]}" for h, on in reissues if on]
    assert_reissues_allowed(
        pre_state_stakes,
        {block_hash: ancestors for block_hash, ancestors in reissues if ancestors},
        rejected_slashes(logged),
        unread_logs,
        f"{offender.name} was slashed again ({', '.join(on_top)}), "
        f"finalized up to #{settled}; {report}",
    )
    for note in noted:
        _REISSUES_SEEN.remove(note)


def _short(stakes: Dict[str, Union[int, str]]) -> Dict[str, Union[int, str]]:
    return {block_hash[:10]: stake for block_hash, stake in stakes.items()}


def _note_reissues(
    offender, reissues: Sequence[Tuple[str, Tuple[str, ...]]], noted: List[str]
) -> None:
    """Ask to keep the shard's data when a block slashes ``offender`` on a
    slashing ancestor. The request stays if the test then fails. A test that
    passes removes it."""
    on_ancestor = [h[:10] for h, ancestors in reissues if ancestors]
    for note in noted:
        _REISSUES_SEEN.remove(note)
    noted.clear()
    if on_ancestor:
        noted.append(f"{offender.name} slashed again in {on_ancestor}")
        _REISSUES_SEEN.extend(noted)


def _reissues(
    client: NodeClient, ro: Node, evidence: Evidence, since: int
) -> List[Tuple[str, Tuple[str, ...]]]:
    """Each finalized block that slashes ``evidence``, with its slashing
    ancestors."""
    slashing = _finalized_slashes(client, ro, since).get(evidence, [])
    return [
        (block_hash, _slashing_ancestors(client, ro, block_hash, set(slashing) - {block_hash}))
        for block_hash in slashing
    ]


def _main_chain(client: NodeClient, ro: Node, top: str, low: int) -> List[BlockMessage]:
    """The blocks from ``top`` down its main parents to height ``low``,
    lowest first."""
    chain = [_fetch(client, top, ro)]
    while chain[-1].body.state.blockNumber > low and chain[-1].header.parentsHashList:
        chain.append(_fetch(client, chain[-1].header.parentsHashList[0].hex(), ro))
    return chain[::-1]


def _assert_epoch_invariants(
    client: NodeClient,
    ro: Node,
    nodes: Sequence[Node],
    offender,
    slashing_blocks: Sequence[str],
    timeouts,
) -> None:
    """At the epoch boundaries after a slash: no finalized block on any
    running node lists a validator without stake, and the offender's bond
    moved to the coop vault once on the finalized chain.

    The epoch length comes from the node. The chain runs until the second
    boundary above the lowest slashing block, so the committee of the first
    boundary reaches the floor of the blocks checked."""
    epoch_length = int(ro.api_get("/epoch")["epochLength"])
    slashed_at = min(_fetch(client, h, ro).body.state.blockNumber for h in slashing_blocks)
    target = epoch_boundaries(slashed_at, slashed_at + 2 * epoch_length, epoch_length)[1]
    assert_chain_advances(
        nodes,
        target,
        timeouts.blocks(3 * epoch_length),
        label=f"to the epoch boundary #{target} after slashing {offender.name}",
    )
    poll_until(
        predicate=lambda: ro.last_finalized_block().blockInfo.blockNumber >= target or None,
        timeout=timeouts.blocks(3 * epoch_length),
        interval=timeouts.poll_interval,
        description=f"the observer finalized to the epoch boundary #{target}",
    )
    top = ro.last_finalized_block().blockInfo
    assert_block_finalized_on_all_nodes(nodes, top.blockHash, timeout=timeouts.finalization * 5)
    boundaries = epoch_boundaries(slashed_at, top.blockNumber, epoch_length)
    assert target in boundaries, (
        f"boundaries {boundaries} above #{slashed_at} up to #{top.blockNumber} miss #{target}"
    )

    windows = [
        (low, min(low + _HEIGHT_PAGE - 1, top.blockNumber))
        for low in range(slashed_at, top.blockNumber + 1, _HEIGHT_PAGE)
    ]
    expected = {
        info.blockHash: info.blockNumber
        for low, high in windows
        for info in ro.get_blocks_by_heights(low, high)
        if ro.is_finalized(info.blockHash)
    }
    assert set(expected.values()) >= set(range(slashed_at, top.blockNumber + 1)), (
        f"the observer has no finalized block at heights "
        f"{sorted(set(range(slashed_at, top.blockNumber + 1)) - set(expected.values()))}"
    )
    listed, unchecked = [], []
    for node in nodes:
        checked: Set[str] = set()
        for low, high in windows:
            for info in node.get_blocks_by_heights(low, high):
                if not node.is_finalized(info.blockHash):
                    continue
                checked.add(info.blockHash)
                bonds = node.get_block(info.blockHash).blockInfo.bonds
                zero = zero_stake_members({b.validator: token_amount.parse(b.stake) for b in bonds})
                if zero:
                    listed.append(f"{node.name} #{info.blockNumber} {info.blockHash[:10]}: {zero}")
        missing = sorted((expected[h], h[:10]) for h in set(expected) - checked)
        if missing:
            unchecked.append(f"{node.name}: {missing}")
    assert not listed, (
        f"finalized blocks list validators without stake after slashing {offender.name} "
        f"(epoch length {epoch_length}, boundaries {boundaries}): {listed}"
    )
    assert not unchecked, (
        f"the committee scan after slashing {offender.name} missed blocks that the "
        f"observer finalized: {unchecked}"
    )

    coop = par_as_string(ro.pos.get_coop_vault()[1])
    series = [
        (
            block.body.state.blockNumber,
            ro.pos.get_bonds(block.blockHash.hex()).get(offender.public_hex, 0),
            ro.vault.get_balance(coop, block.blockHash.hex()),
        )
        for block in _main_chain(client, ro, top.blockHash, slashed_at - 1)
    ]
    moved = moved_once(series, _GENESIS_BONDS[offender.public_hex])
    assert moved is None, f"{offender.name}'s slash on the finalized chain: {moved}"
    logging.info(
        "epoch invariants after slashing %s: boundaries %s, %d node(s), finalized to #%d",
        offender.name,
        boundaries,
        len(nodes),
        top.blockNumber,
    )


def _slashing_ancestors(
    client: NodeClient, ro: Node, block_hash: str, slashing: Set[str]
) -> Tuple[str, ...]:
    """Each block of ``slashing`` among ``block_hash``'s ancestors, walking
    no lower than the lowest of them."""
    if not slashing:
        return ()
    floor = min(_fetch(client, other, ro).body.state.blockNumber for other in slashing)
    found = set()
    seen = set()
    frontier = [block_hash]
    while frontier:
        for parent in _fetch(client, frontier.pop(), ro).header.parentsHashList:
            parent_hash = parent.hex()
            if parent_hash in seen:
                continue
            seen.add(parent_hash)
            if parent_hash in slashing:
                found.add(parent_hash)
            if _fetch(client, parent_hash, ro).body.state.blockNumber > floor:
                frontier.append(parent_hash)
    return tuple(sorted(found))


# ── Offences that are not equivocations ────────────────────────────────────


@dataclass
class _Attack:
    """One shard's attack: v1 and v2 each send one offence as their next
    block, then stay silent, since any further block at that sequence number
    would be an equivocation."""

    client: NodeClient
    ro: Node
    v1: Node
    nodes: List[Node]
    paused: _Paused
    t1: BlockMessage
    t2: BlockMessage
    v1_judges: List[Node]
    v2_judges: List[Node]
    timeouts: object
    forged: List[bytes] = field(default_factory=list)
    held: List[Tuple[bytes, List[Node]]] = field(default_factory=list)
    rejected_v1: Optional[bytes] = None

    def offence(
        self, name: str, block: BlockMessage, sender, verdict, awaits: Optional[bytes] = None
    ) -> bytes:
        """Seal ``block`` as ``sender`` and send it to the sender's judges.
        ``verdict`` maps the block's hash to the log line each judge records,
        or is ``None`` for a block each judge holds until ``awaits``, a block
        it cites, arrives. A judge the test has paused does not take part."""
        block_hash = _seal(block, sender)
        judges = self.v1_judges if sender is VALIDATOR1_ID else self.v2_judges
        judges = [node for node in judges if node not in self.paused]
        logging.info("offence %s: %s", name, block_hash.hex()[:10])
        if verdict is None:
            assert awaits is not None, f"{name}: a held block needs the block it waits for"
            _inject_held(self.client, block, judges, awaits, self.timeouts)
            self.held.append((block_hash, judges))
        else:
            _inject(self.client, block, judges, verdict(block_hash), self.timeouts)
        self.forged.append(block_hash)
        return block_hash


def _block_number(attack: _Attack) -> None:
    block = _next_block(attack.t1, VALIDATOR1_ID)
    block.body.state.blockNumber += 7
    attack.rejected_v1 = attack.offence(
        "block number", block, VALIDATOR1_ID, lambda h: _recorded(h, "InvalidBlockNumber")
    )


def _hash_and_sequence(attack: _Attack) -> None:
    """Offences that occupy no sequence number v1 will reach."""
    wrong_hash = _copy(attack.t1)
    wrong_hash.header.timestamp = attack.t1.header.timestamp + 1
    evil = generate_block_hash()
    wrong_hash.blockHash = evil
    wrong_hash.sig = VALIDATOR1_ID.private_key().sign_block_hash(evil)
    _inject_counted(
        attack.client,
        wrong_hash,
        attack.v1_judges,
        _hash_mismatches,
        "refusing a block whose hash does not match",
        attack.timeouts,
    )
    attack.forged.append(evil)

    wrong_seq = _copy(attack.t1)
    wrong_seq.seqNum = attack.t1.seqNum + 1000
    wrong_seq.header.timestamp = attack.t1.header.timestamp + 1
    attack.offence(
        "sequence number",
        wrong_seq,
        VALIDATOR1_ID,
        lambda h: _recorded(h, "InvalidSequenceNumber"),
    )


def _builds_on_rejected(attack: _Attack) -> None:
    block = _next_block(attack.t2, VALIDATOR2_ID)
    for justification in block.justifications:
        if justification.validator.hex() == VALIDATOR1_ID.public_hex:
            justification.latestBlockHash = attack.rejected_v1
    attack.offence(
        "building on a rejected block", block, VALIDATOR2_ID, None, awaits=attack.rejected_v1
    )


def _unbonded_justification(attack: _Attack) -> None:
    block = _next_block(attack.t1, VALIDATOR1_ID)
    block.justifications.append(
        Justification(
            validator=PrivateKey.generate().get_public_key().to_bytes(),
            latestBlockHash=attack.t1.blockHash,
        )
    )
    _sort_justifications(block)
    attack.offence(
        "justification from an unbonded key",
        block,
        VALIDATOR1_ID,
        lambda h: _recorded(h, "InvalidFollows"),
    )


def _badly_signed_evidence(attack: _Attack) -> None:
    unsigned = _copy(attack.t1)
    unsigned.extraBytes = unsigned.extraBytes + b"\x00"
    unsigned.blockHash = gen_block_hash_from_block(unsigned)
    block = _next_block(attack.t2, VALIDATOR2_ID)
    block.body.systemDeploys.append(_slash_deploy(attack.t1, unsigned, VALIDATOR2_ID))
    attack.offence(
        "slash whose second block v1 never signed",
        block,
        VALIDATOR2_ID,
        lambda h: _recorded(h, "UnauthorizedSlashDeploy"),
    )


def _bonds_field(attack: _Attack) -> None:
    """A real block v1 proposes, with its bonds field changed.

    The node checks a block's bonds only after it replays the block's deploys
    (block summary, then checkpoint, then bonds cache). A block whose state
    hashes the test copied fails replay first, as ``InvalidTransaction``. So
    v1 proposes a real block while every peer is paused, and the test changes
    only the bonds field: replay passes, and the bonds check rejects it.

    v1 stays paused for the rest of the test, so its real block reaches no
    node. That block and the forged one share a sequence number, so a node
    that received both would see an equivocation."""
    others = [node for node in attack.nodes if node is not attack.v1]
    attack.paused.pause(*others)
    attack.v1.deploy_string(_HELLO, VALIDATOR1_ID.private_key())
    real = _fetch(attack.client, attack.v1.propose(), attack.v1)
    attack.paused.pause(attack.v1)
    attack.paused.resume(*others)
    assert real.seqNum == attack.t1.seqNum + 1, (
        f"v1 proposed at sequence number {real.seqNum}, not {attack.t1.seqNum + 1}"
    )
    block = _copy(real)
    halved = 0
    for bond in block.body.state.bonds:
        if bond.validator.hex() == VALIDATOR1_ID.public_hex:
            bond.stake = token_amount.encode(token_amount.decode(bond.stake) // 2)
            halved += 1
    assert halved == 1, "v1's real block carries no bond for v1 to change"
    attack.offence("bonds field", block, VALIDATOR1_ID, lambda h: _recorded(h, "InvalidBondsCache"))


def _not_an_equivocation(attack: _Attack) -> None:
    earlier = _fetch(attack.client, _own_justification(attack.t1).latestBlockHash.hex(), attack.ro)
    assert earlier.sender == attack.t1.sender and earlier.seqNum < attack.t1.seqNum
    block = _next_block(attack.t2, VALIDATOR2_ID)
    block.body.systemDeploys.append(_slash_deploy(attack.t1, earlier, VALIDATOR2_ID))
    attack.offence(
        "slash citing two of v1's blocks at different sequence numbers",
        block,
        VALIDATOR2_ID,
        lambda h: _recorded(h, "UnauthorizedSlashDeploy"),
    )


def _repeated_deploy(attack: _Attack) -> None:
    block = _next_block(attack.t1, VALIDATOR1_ID)
    block.body.deploys[0].CopyFrom(attack.t1.body.deploys[0])
    attack.offence(
        "repeated deploy", block, VALIDATOR1_ID, lambda h: _recorded(h, "InvalidRepeatDeploy")
    )


def _skipped_parents(attack: _Attack) -> None:
    grandparent = _fetch(
        attack.client,
        _fetch(attack.client, attack.t2.header.parentsHashList[0].hex(), attack.ro)
        .header.parentsHashList[0]
        .hex(),
        attack.ro,
    )
    block = _next_block(attack.t2, VALIDATOR2_ID)
    block.header.ClearField("parentsHashList")
    block.header.parentsHashList.append(grandparent.blockHash)
    block.body.state.blockNumber = grandparent.body.state.blockNumber + 1
    justified = _fetch(
        attack.client,
        next(
            j for j in block.justifications if j.validator == grandparent.sender
        ).latestBlockHash.hex(),
        attack.ro,
    )
    verdict = (
        "InvalidParents"
        if justified.seqNum > grandparent.seqNum
        else "InvalidFloor|InvalidRejectedDeploy|InvalidTransaction"
    )
    attack.offence(
        "parents that do not derive its committed floor or state",
        block,
        VALIDATOR2_ID,
        lambda h: _recorded(h, verdict),
    )


_OFFENCE_PAIRS: Dict[str, Tuple[Callable[[_Attack], None], ...]] = {
    "number-hash-sequence-and-rejected-parent": (
        _hash_and_sequence,
        _block_number,
        _builds_on_rejected,
    ),
    "unbonded-justification-and-unsigned-evidence": (
        _unbonded_justification,
        _badly_signed_evidence,
    ),
    "bonds-and-not-an-equivocation": (_bonds_field, _not_an_equivocation),
    "repeated-deploy-and-skipped-parents": (_repeated_deploy, _skipped_parents),
}


# ── Tests ──────────────────────────────────────────────────────────────────


@pytest.mark.timeout(1800)
@pytest.mark.allow_forbidden_patterns(
    "RecordingInvalidBlock",
    "InvalidBondsCache",
    "BondsCacheMismatch",
    "InvalidRepeatDeploy",
    "InvalidTransaction",
    "ComputedPreStateMismatch",
    "ConsumeFailedReplayDivergence",
    "UnableToConsumeSystemDeploy",
    "ObserverReporterUnusedCOMM",
)
@pytest.mark.parametrize("pair", list(_OFFENCE_PAIRS))
def test_rejected_offences_do_not_punish(provider, timeouts, pair: str) -> None:
    """Offences that are not equivocations, sent to every honest node while the
    shard runs: each node reaches the same verdict, no forged block finalizes,
    no slash finalizes, and stake and the committee stay as they were on every
    node.

    An offence that occupies a sequence number leaves its sender unable to sign
    another block there without equivocating, so v1 and v2 each commit one
    such offence per shard and then stay silent; v3 and v4 hold the stake
    that keeps finalizing."""
    with _live_shard(
        provider, timeouts, f"rejected-{pair}", attackers=("validator1", "validator2")
    ) as (shard, client):
        v1, v2 = shard.node("validator1"), shard.node("validator2")
        v3, v4 = shard.node("validator3"), shard.node("validator4")
        ro, nodes = shard.readonly, shard.all_nodes
        start = ro.last_finalized_block().blockInfo.blockNumber
        paused = _Paused()
        try:
            _attacker_block(client, v1, VALIDATOR1_ID, nodes, timeouts)
            attack = _Attack(
                client=client,
                ro=ro,
                v1=v1,
                nodes=nodes,
                paused=paused,
                t1=_attacker_block(client, v1, VALIDATOR1_ID, nodes, timeouts),
                t2=_attacker_block(client, v2, VALIDATOR2_ID, nodes, timeouts),
                v1_judges=[v2, v3, v4, ro],
                v2_judges=[v1, v3, v4, ro],
                timeouts=timeouts,
            )
            for offence in _OFFENCE_PAIRS[pair]:
                offence(attack)

            # An offence can leave its sender paused; check the nodes still running.
            running = [node for node in nodes if node not in paused]
            assert_chain_advances(
                running,
                ro.last_finalized_block().blockInfo.blockNumber + 5,
                timeouts.blocks(30),
                label="after the offences",
            )
            for block_hash in attack.forged:
                _assert_never_finalized(running, block_hash)
            for block_hash, judges in attack.held:
                _assert_never_processed(judges, block_hash)
            assert _finalized_slashes(client, ro, start) == {}
            _await_finalized_stake(ro, _GENESIS_BONDS, timeouts, "unchanged")
            _assert_committee_agreed(running, _GENESIS_BONDS, timeouts)
            _assert_validators_live([(v3, VALIDATOR3_ID), (v4, VALIDATOR4_ID)], running, timeouts)
        finally:
            paused.resume_all()


@pytest.mark.timeout(2400)
@pytest.mark.allow_forbidden_patterns(
    "RecordingInvalidBlock", "InvalidTransaction", "ComputedPreStateMismatch"
)
def test_equivocation_is_slashed_network_wide(provider, timeouts) -> None:
    """Equivocators are slashed once, on every node, whichever node first
    holds the evidence and however late the second block comes.

    1. v1 moves on, then signs a sibling of its previous block and goes quiet;
       only v2 receives the sibling.
    2. v2 signs a sibling of its latest block and goes quiet; v3 first
       receives a block built on the sibling, asks for the sibling as a
       dependency, then receives it. The block claims a pre-state that no
       merge makes, so v3 logs a pre-state mismatch for it, records it as
       ``InvalidTransaction``, and no node finalizes it.
    3. v3's next block slashes v1 again; v4 and the observer reject it, since
       v1 has no stake left, and v3 stays silent.
    4. v3 signs another next block that commits, for v4's recovery, to a
       block of v4 below the one v3's previous block cites. v4 and the
       observer reject it and keep the evidence that the commitment is false,
       and v3 is slashed for it.

    After each slash: it finalizes on every running node, once; finalized
    stake and the committee agree everywhere; every honest validator still
    gets blocks finalized.
    """
    with _live_shard(provider, timeouts, "equivocation") as (shard, client):
        v1, v2 = shard.node("validator1"), shard.node("validator2")
        v3, v4 = shard.node("validator3"), shard.node("validator4")
        ro = shard.readonly
        start = ro.last_finalized_block().blockInfo.blockNumber
        paused = _Paused()
        try:
            running = [v2, v3, v4, ro, shard.boot]
            latest, earlier = _silence_above(
                client,
                paused,
                v1,
                VALIDATOR1_ID,
                ro,
                running,
                timeouts,
                v2.last_finalized_block().blockInfo.blockNumber,
            )
            assert earlier.sender == latest.sender and earlier.seqNum == latest.seqNum - 1
            sibling1 = _copy(earlier)
            sibling1.extraBytes = sibling1.extraBytes + b"\x00"
            _seal(sibling1, VALIDATOR1_ID)
            _inject(
                client,
                sibling1,
                [v2],
                _recorded(sibling1.blockHash, "IgnorableEquivocation"),
                timeouts,
            )
            evidence1 = _evidence(earlier, sibling1)
            stake = dict(_GENESIS_BONDS, **{VALIDATOR1_ID.public_hex: 0})
            _assert_slashed_once_everywhere(
                client, ro, running, VALIDATOR1_ID, evidence1, stake, start, timeouts
            )
            _assert_validators_live(
                [(v2, VALIDATOR2_ID), (v3, VALIDATOR3_ID), (v4, VALIDATOR4_ID)], running, timeouts
            )

            running = [v3, v4, ro, shard.boot]
            latest2, sibling2 = _equivocate(
                client, paused, v2, VALIDATOR2_ID, ro, running, timeouts
            )
            child = _next_block(sibling2, VALIDATOR2_ID)
            forged_pre_state = os.urandom(32)
            child.body.state.preStateHash = forged_pre_state
            child_hash = _seal(child, VALIDATOR2_ID)
            _inject_held(client, child, [v3], sibling2.blockHash, timeouts)
            _assert_never_processed([v3], child_hash)
            _inject(
                client,
                sibling2,
                [v3],
                _recorded(sibling2.blockHash, "AdmissibleEquivocation"),
                timeouts,
            )
            # Only the test sent the child, so v3 validates it now only if it
            # held the child until the sibling arrived.
            wait_for_log_match(v3, _processing(child_hash), timeouts.command)
            wait_for_log_match(v3, _pre_state_mismatch(forged_pre_state), timeouts.command)
            wait_for_log_match(v3, _recorded(child_hash, "InvalidTransaction"), timeouts.command)
            stake[VALIDATOR2_ID.public_hex] = 0
            _assert_slashed_once_everywhere(
                client,
                ro,
                running,
                VALIDATOR2_ID,
                _evidence(latest2, sibling2),
                stake,
                start,
                timeouts,
            )
            _assert_never_finalized(running, child_hash)
            _assert_validators_live([(v3, VALIDATOR3_ID), (v4, VALIDATOR4_ID)], running, timeouts)

            running = [v4, ro, shard.boot]
            t3 = _silence(client, paused, v3, VALIDATOR3_ID, ro, running, timeouts)
            again = _next_block(t3, VALIDATOR3_ID)
            again.body.systemDeploys.append(_slash_deploy(earlier, sibling1, VALIDATOR3_ID))
            again_hash = _seal(again, VALIDATOR3_ID)
            _inject(
                client,
                again,
                [v4, ro],
                _recorded(again_hash, "UnauthorizedSlashDeploy"),
                timeouts,
            )
            assert_chain_advances(
                running,
                ro.last_finalized_block().blockInfo.blockNumber + 5,
                timeouts.blocks(30),
                label="after the second slash of v1",
            )
            _assert_never_finalized(running, again_hash)
            _await_finalized_stake(ro, stake, timeouts, "unchanged by the second slash")
            _assert_validators_live([(v4, VALIDATOR4_ID)], running, timeouts)

            lie = _false_commitment(client, ro, t3)
            lie_hash = _seal(lie, VALIDATOR3_ID)
            _inject(client, lie, [v4, ro], _recorded(lie_hash, r"\w+"), timeouts)
            for node in (v4, ro):
                wait_for_log_match(node, _KEPT_LIE, timeouts.command)
            stake[VALIDATOR3_ID.public_hex] = 0
            _assert_slashed_once_everywhere(
                client, ro, running, VALIDATOR3_ID, (lie_hash,), stake, start, timeouts
            )
            _assert_never_finalized(running, lie_hash)
            _assert_validators_live([(v4, VALIDATOR4_ID)], running, timeouts)
        finally:
            paused.resume_all()
        names = [node.name for node in shard.all_nodes]
    _assert_rejections_only_of(provider, names, v3.name, child_hash, forged_pre_state)


def _child_by(client: NodeClient, node: Node, identity, parent: bytes) -> Optional[str]:
    """The hash of a recent block on ``node`` that ``identity`` built on
    ``parent``, once there is one."""
    for info in node.get_blocks(10):
        if info.sender != identity.public_hex:
            continue
        if parent in _fetch(client, info.blockHash, node).header.parentsHashList:
            return info.blockHash
    return None


_DEPENDENCY_DEPTH = 5


def _holds(node: Node, block_hash: str) -> bool:
    try:
        node.get_block(block_hash)
        return True
    except Exception:
        return False


def _read_dependencies(client: NodeClient, node: Node, block: BlockMessage, lfb: str, floor: int):
    """The blocks that ``block`` depends on, read from ``node`` while it
    runs, keyed by hex hash, with the last finalized block ``lfb``. The read
    stops at ``lfb`` and below block number ``floor``."""
    blocks: Dict[str, BlockMessage] = {}

    def read(block_hash: str) -> BlockMessage:
        if block_hash not in blocks:
            blocks[block_hash] = _fetch(client, block_hash, node)
        return blocks[block_hash]

    read(lfb)
    block_dependencies(read, block, read_limit(read, lfb, floor))
    return blocks


def _give_missing(
    client: NodeClient,
    node: Node,
    block: BlockMessage,
    known: Dict[str, BlockMessage],
    timeouts,
) -> None:
    """Send ``node`` each block that ``block`` depends on and ``node`` does
    not hold, each after the blocks that it cites, and wait until ``node``
    holds each one. ``known`` holds the blocks that the test read before it
    paused their proposers. A block that a node proposed just before the
    test paused it can reach some nodes and not others. A node that lacks it
    cannot get it while every node that holds it is paused."""

    def node_holds(block_hash: str) -> bool:
        if _holds(node, block_hash):
            return True
        if block_hash in known:
            return False
        try:
            poll_until(
                predicate=lambda: _holds(node, block_hash) or None,
                timeout=timeouts.command,
                interval=timeouts.poll_interval,
                description=f"block {block_hash[:10]}... visible on {node.name}",
            )
            return True
        except TimeoutError:
            return False

    def known_block(block_hash: str) -> BlockMessage:
        assert block_hash in known, (
            f"setup: {node.name} lacks block {block_hash[:10]}..., a dependency of "
            f"{block.blockHash.hex()[:10]}..., and the test did not read it before the pause"
        )
        return known[block_hash]

    for dependency in block_dependencies(known_block, block, node_holds):
        block_hash = dependency.blockHash.hex()
        client.send_block(dependency, node)
        try:
            wait_for_block_visible(node, block_hash, timeouts.finalization)
        except TimeoutError as exc:
            raise AssertionError(
                f"setup: {node.name} did not accept block {block_hash[:10]}... "
                f"(number {dependency.body.state.blockNumber}), a dependency of "
                f"{block.blockHash.hex()[:10]}...: {exc}"
            ) from exc


@pytest.mark.timeout(2400)
@pytest.mark.allow_forbidden_patterns("RecordingInvalidBlock")
def test_twins_are_judged_alike_whichever_arrives_first(provider, timeouts) -> None:
    """v1 runs two nodes with one key, the second started from a copy of the
    first's signing record once v1 has signed a block, and each proposes a block carrying its own deploy
    at the same sequence number, then goes quiet. v2 and v3
    receive v1's block first, and v2 builds on it; v4 receives the other
    node's block first. A node learns of a block from an announcement and
    then asks the announcer for it, so a node receives a block only from the
    test while every node holding it is paused, and each node's order is
    exact.

    Regardless of arrival order, every running node accepts v2's block,
    finalizes v1's block and its deploy, and slashes v1 once. v4 holds v1's
    deploy only in the block it recorded as the equivocation.
    """
    with _live_shard(provider, timeouts, "twin-order", attackers=("validator1",)) as (
        shard,
        client,
    ):
        v1, v2 = shard.node("validator1"), shard.node("validator2")
        v3, v4 = shard.node("validator3"), shard.node("validator4")
        ro, boot = shard.readonly, shard.boot
        start = ro.last_finalized_block().blockInfo.blockNumber
        _attacker_block(client, v1, VALIDATOR1_ID, [v2, v3, v4, ro, boot], timeouts)
        double = shard.attach_joiner(
            ValidatorIdentity(
                name="validator1-double",
                private_hex=VALIDATOR1_ID.private_hex,
                public_hex=VALIDATOR1_ID.public_hex,
            ),
            cli_options={"--heartbeat-disabled": "", **_EPOCH_LENGTH},
            signing_record_of=v1,
        )
        lfb_info = ro.last_finalized_block().blockInfo
        lfb = lfb_info.blockHash
        floor = lfb_info.blockNumber - _DEPENDENCY_DEPTH
        for node in (double, v2, v3, v4):
            wait_for_block_visible(node, lfb, timeouts.finalization * 3)
        equivocation = "IgnorableEquivocation|AdmissibleEquivocation"
        paused = _Paused()
        try:
            paused.pause(double, v2, v3, v4, ro, boot)
            v1.deploy_string(_HELLO, VALIDATOR1_ID.private_key())
            proposed = _fetch(client, v1.propose(), v1)
            proposed_deps = _read_dependencies(client, v1, proposed, lfb, floor)
            paused.pause(v1)
            paused.resume(double)
            double.deploy_string(_HELLO, VALIDATOR1_ID.private_key())
            twin = _fetch(client, double.propose(), double)
            twin_deps = _read_dependencies(client, double, twin, lfb, floor)
            paused.pause(double)
            assert twin.seqNum == proposed.seqNum, (
                f"v1's second node proposed at sequence number {twin.seqNum}, not "
                f"{proposed.seqNum}: it held v1's block before proposing"
            )
            assert proposed.blockHash.hex() not in twin_deps, (
                "the twin cites v1's proposed block, so v4 cannot receive the twin first"
            )

            paused.resume(v2, v3)
            for node in (v2, v3):
                _give_missing(client, node, proposed, proposed_deps, timeouts)
                client.send_block(proposed, node)
            for node in (v2, v3):
                wait_for_block_visible(node, proposed.blockHash.hex(), timeouts.finalization)
            built_on = poll_until(
                predicate=lambda: _child_by(client, v2, VALIDATOR2_ID, proposed.blockHash),
                timeout=timeouts.finalization * 3,
                interval=timeouts.poll_interval,
                description="v2's block built on v1's proposed block",
            )
            _give_missing(client, v3, twin, twin_deps, timeouts)
            _inject(client, twin, [v3], _recorded(twin.blockHash, equivocation), timeouts)

            paused.pause(v2, v3)
            paused.resume(v4)
            _give_missing(client, v4, twin, twin_deps, timeouts)
            client.send_block(twin, v4)
            wait_for_block_visible(v4, twin.blockHash.hex(), timeouts.finalization)
            paused.resume(v2, v3, ro, boot)
            wait_for_log_match(
                v4, _recorded(proposed.blockHash, equivocation), timeouts.finalization * 3
            )

            running = [v2, v3, v4, ro, boot]
            for block_hash in (built_on, proposed.blockHash.hex()):
                assert_block_finalized_on_all_nodes(
                    running, block_hash, timeout=timeouts.finalization * 5
                )
            sig = proposed.body.deploys[0].deploy.sig.hex()
            verdicts = resolve_deploy_verdicts(
                running, [sig], timeouts.finalization * 5, label="v1's proposed deploy"
            )
            assert verdicts.finalized == [sig], (
                f"v1's proposed deploy is finalized on every node: {verdicts.summary()}"
            )
            stake = dict(_GENESIS_BONDS, **{VALIDATOR1_ID.public_hex: 0})
            _assert_slashed_once_everywhere(
                client,
                ro,
                running,
                VALIDATOR1_ID,
                _evidence(proposed, twin),
                stake,
                start,
                timeouts,
            )
        finally:
            paused.resume_all()


@pytest.mark.timeout(2400)
@pytest.mark.parametrize("absence", ["paused", "restored-with-record", "restored-without-record"])
def test_uneven_proposing_is_not_punished(provider, timeouts, absence: str) -> None:
    """v2 stays silent for 40 blocks while the others propose, then returns:
    paused, or with its data wiped and restored from its peers, with or
    without its signing record. Nobody is slashed, stake and the committee are
    unchanged on every node, and v2 gets blocks finalized again.

    A restored v2 signs above every block it signed before. Without its
    record it recovers first, to its latest block, which its peers hold."""
    with _live_shard(provider, timeouts, f"uneven-proposing-{absence}") as (shard, client):
        v1, v2 = shard.node("validator1"), shard.node("validator2")
        v3, v4 = shard.node("validator3"), shard.node("validator4")
        ro, nodes = shard.readonly, shard.all_nodes
        start = ro.last_finalized_block().blockInfo.blockNumber
        running = [v1, v3, v4, ro, shard.boot]
        if absence == "paused":
            paused = _Paused()
            paused.pause(v2)
            try:
                assert_chain_advances(running, start + 40, timeouts.blocks(60), label="v2 silent")
            finally:
                paused.resume_all()
        else:
            poll_until(
                predicate=lambda: blocks_of(ro, VALIDATOR2_ID) or None,
                timeout=timeouts.blocks(10),
                interval=timeouts.poll_interval,
                description="a block of v2 held by the observer before v2 stops",
            )
            v2.stop()
            assert_chain_advances(running, start + 40, timeouts.blocks(60), label="v2 stopped")
            before = blocks_of(ro, VALIDATOR2_ID)
            v2.wipe(keep_signing_record=absence == "restored-with-record")
            v2.start(timeouts.node_startup)
            assert_sequence_resumed(
                client,
                ro,
                VALIDATOR2_ID,
                before,
                recovered=absence == "restored-without-record",
                timeout=timeouts.finalization * 5,
            )
        _assert_validators_live([(v2, VALIDATOR2_ID)], nodes, timeouts)
        assert _finalized_slashes(client, ro, start) == {}
        _await_finalized_stake(ro, _GENESIS_BONDS, timeouts, "unchanged")
        _assert_committee_agreed(nodes, _GENESIS_BONDS, timeouts)
