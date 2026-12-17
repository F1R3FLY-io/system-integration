"""The leaky bucket on one live shard, through a validator set that changes.

Five validators with stakes 500, 400, 300, 200 and 100 run under the liveness
profile (a fast drain and short epochs), with a readonly observer and
background deploy load throughout. One scenario runs in phases that overlap on
purpose: a validator flaps short of ejection and refills each time; then a
validator joins and another leaves while a third goes silent and is ejected by
a claim the leaver votes on; once the leaver has gone, the ejected validator's
paid rejoin reinstates it while a fourth validator goes silent; that one is
ejected, its rejoin with too small a topup is refused, and it is slashed when
its grace ends; the leaver is paid when its quarantine ends.

Each ejected validator rejoins once, with at least a claim deadline of its
grace left, and no step waits for a state that a later state can replace. A
rejoin that starts with too little grace fails naming the cause.

Each step is detected from the honest validators' liveness reports
(``GET /api/validator-liveness`` on the admin port) and its outcome is checked
against the PoS contract, read on the observer at the same finalized block.
"""

import logging
import statistics
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set

import pytest
from f1r3fly.crypto import PrivateKey
from f1r3fly.par import par_as_string

from ...infra.assertions import (
    assert_bonds_map_consistent_across_nodes,
    assert_deploy_block_finalized_on_all_nodes,
    collect_forensics,
    common_finalized_anchor,
    finalized_deploy_cost,
)
from ...infra.background_load import (
    BackgroundLoad,
    assert_vault_transfers_reconciled,
    vault_transfers,
)
from ...infra.config import (
    LIVENESS_PROFILE_CLI_OPTIONS,
    LIVENESS_PROFILE_EPOCH_LENGTH,
    ShardConfig,
)
from ...infra.keys import (
    VALIDATOR1_ID,
    VALIDATOR2_ID,
    VALIDATOR3_ID,
    VALIDATOR4_ID,
    VALIDATOR5_ID,
    VALIDATOR6_ID,
)
from ...infra.polling import poll_until, wait_for_block_visible
from ...infra.shard import Shard

logger = logging.getLogger(__name__)

pytestmark = pytest.mark.xdist_group("liveness")

_GENESIS = (
    (VALIDATOR1_ID, 500),
    (VALIDATOR2_ID, 400),
    (VALIDATOR3_ID, 300),
    (VALIDATOR4_ID, 200),
    (VALIDATOR5_ID, 100),
)
_STAKE = {identity.public_hex: stake for identity, stake in _GENESIS}
_JOINER_STAKE = 100

_V1, _V2, _LEAVER, _A, _B = (identity.public_hex for identity, _ in _GENESIS)
_JOINER = VALIDATOR6_ID.public_hex
_NAME = {
    identity.public_hex: identity.name for identity in (*(i for i, _ in _GENESIS), VALIDATOR6_ID)
}

# Well below the shortfall of any drained bucket (at least a tenth of B's 100),
# so every voter refuses it.
_SHORT_TOPUP = 1
# Bucket levels and shortfalls are reported in `1 / _PPM` of a bond unit.
_PPM = 1_000_000
# The whole stake covers any shortfall, so every voter backs it.
_FULL_TOPUP = _STAKE[_A]

# Heights the shard runs at mixed stakes before anything changes.
_HOLD_HEIGHTS = 30
# The join and the leave are submitted this many heights into an epoch, so
# they finalize before its closing boundary. That boundary seats a committee
# picked before the withdrawal, which holds the leaver for one more epoch, and
# picks the next committee with the joiner and without the leaver; the one
# after seats that committee and unbonds the leaver. A is silenced this many heights into the
# epoch between those two boundaries, and the ejection claim against A opens
# about 20 heights later (drain, observation window, inclusion), about 8
# before the second boundary. The leaver is in the claim's electorate while
# the claim's floor is below that boundary, and A's rejoin can start only
# once the leave is finalized. A's grace (the claim plus two epochs) must then
# still hold the claim deadline plus slack: the claim may open at most an
# epoch less that slack before the leave is finalized. With 30-height epochs
# both ends lie about a dozen heights from where the claim opens.
_EPOCH_OFFSET = range(1, 5)
# Budget for any one step, in blocks: the slowest step waits out two epochs of
# grace.
_STEP_BLOCKS = 200
# Blocks beyond the claim deadline a rejoin needs before its grace ends: the
# rejoin deploy's inclusion and the decision's finalization.
_DECISION_SLACK_BLOCKS = 5
_FUNDED = 50_000_000_000_000_000

# A is paused until it has used these fractions of its headroom above the
# threshold, then resumed, and must refill without any reporter acting on it.
_FLAP_DEPTHS = (0.5, 0.95)
# Then it is paused until a reporter sees it drained, this many times.
_DIPS = 3
# A dip is resumed at most this many blocks below the threshold, or the poll
# was too slow to test the boundary. The rest of the observation window covers
# A's recovery: reconnecting and acknowledging new blocks.
_DIP_RESUME_LIMIT = 5
_OBSERVATION_WINDOW = int(LIVENESS_PROFILE_CLI_OPTIONS["--leaky-bucket-eject-observation-blocks"])
# A flap's pause ends within about a block of its trigger only at this poll.
_FLAP_POLL = 0.25
# Windows shorter than this many blocks are not measured for earnings.
_EARNINGS_MIN_BLOCKS = 20
# The most heights one block listing returns (the node's max-blocks-limit).
_MAX_BLOCKS_DEPTH = 100
_REWARD_PPM = int(LIVENESS_PROFILE_CLI_OPTIONS["--leaky-bucket-reward-rate-ppm"])

_LOAD_KEY = PrivateKey.from_seed(71001)
_LOAD_DESTINATION = PrivateKey.from_seed(71002).get_public_key().get_vault_address()
_LOAD_AMOUNT = 1


class _ViolationError(AssertionError):
    """A property that must hold on every poll does not. ``poll_until``
    retries every exception, so a probe hands this back as its result to end
    the poll at once."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise _ViolationError(message)


def _vault(identity) -> str:
    return identity.private_key().get_public_key().get_vault_address()


def _bucket(report: dict, validator: str) -> Optional[dict]:
    return next((b for b in report["localView"]["buckets"] if b["validator"] == validator), None)


def _stakes(entries: List[dict]) -> Dict[str, int]:
    return {e["validator"]: int(e["stake"]) for e in entries if int(e["stake"]) > 0}


def _ejected(report: dict) -> Set[str]:
    """The validators the report's finalized block records as ejected: each
    has a grace end."""
    return {g["validator"] for g in report["finalizedState"]["graceEnds"]}


def _headroom_used(bucket: dict) -> float:
    full = int(bucket["capacity"]) * _PPM
    return (full - int(bucket["level"])) / (full - int(bucket["threshold"]))


def _full(bucket: Optional[dict]) -> bool:
    return bucket is not None and int(bucket["level"]) == int(bucket["capacity"]) * _PPM


def _claims(report: dict, family: str, target: str) -> List[dict]:
    return [
        c
        for c in report["finalizedState"]["claims"]
        if c["family"] == family and c["target"] == target
    ]


def _standing(report: dict, validator: str) -> dict:
    """What one report says about ``validator``, for failure messages."""
    state = report["finalizedState"]
    return {
        "tip": report["localView"]["tipHeight"],
        "stake": _stakes(state["bonds"]).get(validator),
        "ejected": validator in _ejected(report),
        "graceEnd": next(
            (g["graceEnd"] for g in state["graceEnds"] if g["validator"] == validator), None
        ),
        "claims": [c for c in state["claims"] if c["target"] == validator],
    }


@dataclass
class _Run:
    """Polls the reporters' liveness reports. On every poll no reporter may
    see a producer drained, or any protected validator offered, claimed or
    ejected, and an ejected validator keeps its bond until a slash at or after
    its grace end. Logs when each step is first seen."""

    shard: Shard
    timeouts: object
    reporters: List[str]
    producers: Set[str]
    protected: Set[str]
    paused: Set[str] = field(default_factory=set)
    # Ejected validator -> (its bond, its grace end).
    frozen: Dict[str, tuple] = field(default_factory=dict)
    started: float = field(default_factory=time.monotonic)
    steps: Dict[str, tuple] = field(default_factory=dict)
    tightest: Dict[str, float] = field(default_factory=dict)
    samples: List[dict] = field(default_factory=list)
    earnings: Dict[str, List[dict]] = field(default_factory=dict)

    @property
    def observer(self):
        return self.shard.readonly

    def live(self) -> list:
        paused = [self.shard.node(name) for name in self.paused]
        return [n for n in self.shard.all_nodes if all(n is not p for p in paused)]

    def pause(self, name: str) -> None:
        self.shard.node(name).pause()
        self.paused.add(name)

    def unpause(self, name: str) -> None:
        self.shard.node(name).unpause()
        self.paused.discard(name)

    def reports(self) -> List[dict]:
        reports = [self.shard.node(name).validator_liveness() for name in self.reporters]
        for name, report in zip(self.reporters, reports):
            offers = set((report["decision"] or {}).get("ejectionOffers", []))
            claimed = {c["target"] for c in report["localView"]["openEjectionClaims"]} | {
                c["target"] for c in report["finalizedState"]["claims"] if c["family"] == "eject"
            }
            ejected = _ejected(report)
            for key in self.protected:
                who = _NAME[key]
                if key in offers:
                    below = (_bucket(report, key) or {}).get("blocksBelowThreshold")
                    raise _ViolationError(
                        f"{name} offers {who} for ejection, {below} blocks below the threshold "
                        f"against a window of {_OBSERVATION_WINDOW}"
                    )
                _require(key not in claimed, f"{name} sees an ejection claim against {who}")
                _require(key not in ejected, f"{name} sees {who} ejected")
            for key in self.producers:
                bucket = _bucket(report, key)
                if bucket is None:
                    continue
                _require(
                    not bucket["drained"], f"{name} sees producer {_NAME[key]} drained: {bucket}"
                )
                margin = int(bucket["level"]) / int(bucket["threshold"])
                self.tightest[key] = min(self.tightest.get(key, margin), margin)
            state = report["finalizedState"]
            stakes = _stakes(state["bonds"])
            for key, (stake, grace_end) in self.frozen.items():
                held = stakes.get(key)
                _require(
                    held == stake or (held is None and state["blockNumber"] >= grace_end),
                    f"{name} sees {_NAME[key]}'s bond at {held} by finalized block "
                    f"{state['blockNumber']}: it holds {stake} until a slash at or after "
                    f"its grace end {grace_end}",
                )
        return reports

    def step(
        self,
        name: str,
        seen: Callable[[List[dict]], bool],
        interval: Optional[float] = None,
        blocks: int = _STEP_BLOCKS,
    ) -> List[dict]:
        def probe():
            try:
                current = self.reports()
                return current if seen(current) else None
            except _ViolationError as violation:
                return violation

        current = poll_until(
            probe,
            timeout=self.timeouts.blocks(blocks),
            interval=interval or self.timeouts.poll_interval,
            description=f"liveness step {name}",
        )
        if isinstance(current, _ViolationError):
            raise current
        tip = max(r["localView"]["tipHeight"] for r in current)
        self.steps[name] = (round(time.monotonic() - self.started, 1), tip)
        logger.info("liveness step %s at %ss, tip %s", name, *self.steps[name])
        self.measure_earnings()
        return current

    def measure_earnings(self) -> None:
        """Records what each producer earned since the last step, as
        validator 1 sees it: ``e`` is its credit over its drain and holds it
        at 1 or more, ``p`` its blocks over its share of the blocks, and
        ``q`` its blocks' mean reward factor."""
        node = self.shard.node("validator1")
        report = node.validator_liveness()
        view = report["localView"]
        sample = {
            "tip": view["tipHeight"],
            "producers": set(self.producers),
            "members": len(view["tipCommittee"]),
            "buckets": {b["validator"]: b for b in view["buckets"]},
        }
        previous = self.samples[-1] if self.samples else None
        self.samples.append(sample)
        if previous is None:
            return
        heights = sample["tip"] - previous["tip"]
        if heights > _MAX_BLOCKS_DEPTH - 5:
            return
        blocks = [
            b
            for b in node.get_blocks(depth=heights + 5)
            if previous["tip"] < b.blockNumber <= sample["tip"]
        ]
        if len(blocks) < _EARNINGS_MIN_BLOCKS:
            return
        drain_ppm = report["params"]["lambdaPpm"]
        for key in previous["producers"] & sample["producers"]:
            before, after = previous["buckets"].get(key), sample["buckets"].get(key)
            if before is None or after is None or before["capacity"] != after["capacity"]:
                continue
            credited = (
                int(after["level"])
                + int(after["overflow"])
                - int(before["level"])
                - int(before["overflow"])
            )
            drained = int(after["capacity"]) * drain_ppm * len(blocks)
            e = 1 + credited / drained
            own = sum(1 for b in blocks if b.sender.lower() == key.lower())
            p = own * sample["members"] / len(blocks)
            q = e * drain_ppm / (p * _REWARD_PPM) if own else None
            self.earnings.setdefault(key, []).append(
                {"tip": sample["tip"], "blocks": len(blocks), "e": e, "p": p, "q": q}
            )

    def every(
        self,
        name: str,
        seen: Callable[[dict], bool],
        interval: Optional[float] = None,
        blocks: int = _STEP_BLOCKS,
    ) -> List[dict]:
        return self.step(name, lambda rs: all(seen(r) for r in rs), interval, blocks)

    def caught_up(self, step: str, node_name: str) -> List[dict]:
        """Waits until ``node_name``'s tip is within 2 heights of every
        reporter's."""

        def seen(reports: List[dict]) -> bool:
            tip = self.shard.node(node_name).validator_liveness()["localView"]["tipHeight"]
            return tip >= min(r["localView"]["tipHeight"] for r in reports) - 2

        return self.step(step, seen)

    def epoch_start(self, step: str, after: int = 0) -> int:
        """Waits until every reporter's tip is past ``after`` and a few heights
        into an epoch. Returns the boundary that closes that epoch."""
        epoch = LIVENESS_PROFILE_EPOCH_LENGTH

        def seen(report: dict) -> bool:
            tip = report["localView"]["tipHeight"]
            return tip > after and tip % epoch in _EPOCH_OFFSET

        started = self.every(step, seen)
        return (max(r["localView"]["tipHeight"] for r in started) // epoch + 1) * epoch

    def contract(self, report: dict) -> dict:
        """The PoS state at ``report``'s finalized block, read on the observer,
        after checking it agrees with what the report shows."""
        state = report["finalizedState"]
        block_hash = state["blockHash"]
        wait_for_block_visible(self.observer, block_hash, timeout=self.timeouts.finalization * 3)
        pos = self.observer.pos
        read = {
            "bonds": {k: v for k, v in pos.get_bonds(block_hash).items() if v > 0},
            "active": pos.get_active_validators(block_hash),
            "ejected": pos.get_ejected_validators(block_hash),
            "pendingRejoins": pos.get_pending_rejoins(block_hash),
            "ejectionEvidence": pos.get_ejection_evidence(block_hash),
            "freezes": pos.get_freeze_history(block_hash),
            "withdrawers": pos.get_withdrawers(block_hash),
            "rewards": pos.get_rewards(block_hash),
        }
        assert read["bonds"] == _stakes(state["bonds"]), (
            f"bonds at {block_hash[:12]}: contract {read['bonds']}, report {state['bonds']}"
        )
        assert read["active"] == set(state["activeValidators"]), (
            f"active set at {block_hash[:12]}: contract {read['active']}, "
            f"report {state['activeValidators']}"
        )
        assert set(read["ejected"]) == _ejected(report), (
            f"ejected at {block_hash[:12]}: contract {set(read['ejected'])}, "
            f"report {state['graceEnds']}"
        )
        return read

    def balance(self, address: str, report: dict) -> int:
        block_hash = report["finalizedState"]["blockHash"]
        wait_for_block_visible(self.observer, block_hash, timeout=self.timeouts.finalization * 3)
        return self.observer.get_vault().get_balance(address, block_hash)


def _flap(run: _Run, name: str, depth: Optional[float]) -> None:
    """Pauses A until the deepest reporter sees it ``depth`` of the way from
    full to the threshold, or, at ``None``, until one sees it drained. Then
    resumes it and waits until every reporter sees it full. A stays
    protected throughout, so no reporter may offer, claim or eject it."""
    run.producers.discard(_A)
    run.pause("validator4")

    def reached(reports: List[dict]) -> bool:
        buckets = [_bucket(r, _A) for r in reports]
        if depth is None:
            return any(b["drained"] for b in buckets)
        return max(_headroom_used(b) for b in buckets) >= depth

    paused = run.step(f"{name}_paused", reached, interval=_FLAP_POLL)
    run.unpause("validator4")
    resumed = max(_bucket(r, _A)["blocksBelowThreshold"] for r in paused)
    if depth is None:
        assert resumed <= _DIP_RESUME_LIMIT, (
            f"A resumed {resumed} blocks below the threshold: the test polled too slowly "
            "to resume it well inside the observation window"
        )
    deepest = resumed

    def refilled(reports: List[dict]) -> bool:
        nonlocal deepest
        buckets = [_bucket(r, _A) for r in reports]
        deepest = max(deepest, *(b["blocksBelowThreshold"] for b in buckets))
        return all(_full(b) for b in buckets)

    run.step(f"{name}_full", refilled, interval=_FLAP_POLL)
    logger.info(
        "%s: A resumed %s blocks below the threshold, deepest %s of a window of %s",
        name,
        resumed,
        deepest,
        _OBSERVATION_WINDOW,
    )
    run.producers.add(_A)


def _await_ejection(run: _Run, prefix: str, key: str) -> tuple:
    """Waits for the silenced ``key`` to drain, be claimed and be ejected.
    Each step also accepts any later state, so a step that starts late never
    waits for a state that has passed. Checks honest nodes and the contract
    agree on its grace end, and from then on holds it to its bond until a
    slash at or after that grace end. Returns the ejection claim if a poll saw
    it open, the reports that saw it ejected, the grace end, and the
    contract's ejection record, whose snapshot is the claim's electorate."""

    def ejected_by(report: dict) -> bool:
        return key in _ejected(report)

    def claimed(report: dict) -> bool:
        return bool(_claims(report, "eject", key)) or ejected_by(report)

    run.every(
        f"{prefix}_drained",
        lambda r: bool((_bucket(r, key) or {}).get("drained")) or claimed(r),
    )
    opened = run.step(f"{prefix}_claimed", lambda rs: any(claimed(r) for r in rs))
    claim = next((c for r in opened for c in _claims(r, "eject", key)), None)
    ejected = run.every(f"{prefix}_ejected", ejected_by)
    grace_ends = {
        g["graceEnd"]
        for r in ejected
        for g in r["finalizedState"]["graceEnds"]
        if g["validator"] == key
    }
    assert len(grace_ends) == 1, f"honest nodes disagree on {_NAME[key]}'s grace end: {grace_ends}"
    grace_end = grace_ends.pop()
    record = run.contract(ejected[0])["ejected"][key]
    assert record["graceEnd"] == grace_end, f"contract grace end {record}, reports {grace_end}"
    run.frozen[key] = (_STAKE[key], grace_end)
    return claim, ejected, grace_end, record


def _rejoin(run: _Run, identity, topup: int, grace_end: int, context: str = "") -> int:
    """``identity``'s rejoin with ``topup``, signed by it and submitted
    through validator 1. Refuses to start unless a claim opened now can be
    decided before ``grace_end``; ``context`` explains a late start. Returns
    the phlo it cost the rejoiner."""
    reports = run.reports()
    report = reports[0]
    tip = max(r["localView"]["tipHeight"] for r in reports)
    needed = report["params"]["claimDeadlineBlocks"] + _DECISION_SLACK_BLOCKS
    logger.info(
        "%s before its rejoin: %s, %s blocks of grace beyond the %s a decision needs",
        identity.name,
        _standing(report, identity.public_hex),
        grace_end - tip - needed,
        needed,
    )
    assert grace_end - tip >= needed, (
        f"{identity.name}'s rejoin would open after tip {tip} with its grace ending at "
        f"{grace_end}: a rejoin claim needs up to {needed} blocks to be decided. {context}"
    )
    v1 = run.shard.node("validator1")
    deploy_id = v1.pos.rejoin_from_ejection(identity.private_key(), topup)
    block_hash = assert_deploy_block_finalized_on_all_nodes(
        v1, deploy_id, run.live(), run.timeouts.finalization * 3
    )
    result = v1.pos.read_result(deploy_id, block_hash)
    assert result.success, f"the rejoin with topup {topup} did not open: {result}"
    return finalized_deploy_cost(v1, deploy_id, block_hash)


@pytest.fixture
def liveness_shard(provider, timeouts):
    config = ShardConfig(
        bonds=list(_GENESIS),
        heartbeat=True,
        include_readonly=True,
        extra_wallets=[
            (_vault(VALIDATOR4_ID), _FUNDED),
            (_vault(VALIDATOR5_ID), _FUNDED),
            (_vault(VALIDATOR6_ID), _FUNDED),
            (_LOAD_KEY.get_public_key().get_vault_address(), _FUNDED),
            (_LOAD_DESTINATION, _FUNDED),
        ],
        global_cli_options=dict(LIVENESS_PROFILE_CLI_OPTIONS),
    )
    shard = Shard.create(provider, config, timeouts)
    try:
        yield shard
    finally:
        shard.destroy()


@pytest.mark.timeout(3600)
def test_ejection_rejoin_and_slashing_while_validators_join_and_leave(
    liveness_shard, timeouts
) -> None:
    shard = liveness_shard
    run = _Run(
        shard,
        timeouts,
        reporters=["validator1", "validator2", "validator5"],
        producers={_V1, _V2, _LEAVER, _A, _B},
        protected={_V1, _V2, _LEAVER, _A, _B},
    )
    load = BackgroundLoad(
        [shard.node("validator1"), shard.node("validator2")],
        vault_transfers(_LOAD_KEY, _LOAD_DESTINATION, _LOAD_AMOUNT),
        name="liveness-load",
    )
    start = run.reports()[0]
    load_source = _LOAD_KEY.get_public_key().get_vault_address()
    source_before = run.balance(load_source, start)
    destination_before = run.balance(_LOAD_DESTINATION, start)
    load.start()
    try:
        joiner_ready_at = _scenario(run, load)
    except Exception as exc:
        try:
            forensics = collect_forensics(run.live(), label="validator-liveness")
        except Exception as probe_exc:  # noqa: BLE001 — never mask the real failure
            forensics = f"(forensics unavailable: {type(probe_exc).__name__}: {probe_exc})"
        raise AssertionError(f"{exc}\n{forensics}") from exc
    finally:
        load.stop()

    live = run.live()
    assert not load.errors, f"background load submissions failed: {load.errors[:5]}"
    assert_vault_transfers_reconciled(
        load,
        live,
        _LOAD_KEY,
        _LOAD_DESTINATION,
        _LOAD_AMOUNT,
        source_before,
        destination_before,
        timeouts,
        "liveness-load",
        joined=[(shard.node(VALIDATOR6_ID.name), joiner_ready_at)],
    )
    anchor = common_finalized_anchor(live, timeouts.finalization * 3)
    assert_bonds_map_consistent_across_nodes(
        live,
        anchor,
        {_V1: _STAKE[_V1], _V2: _STAKE[_V2], _A: _STAKE[_A], _JOINER: _JOINER_STAKE},
        timeout=timeouts.finalization,
    )
    logger.info("liveness steps (seconds, tip height): %s", run.steps)
    logger.info(
        "tightest level as a multiple of the threshold: %s",
        {_NAME[k]: round(v, 3) for k, v in run.tightest.items()},
    )
    for key, windows in run.earnings.items():
        qs = [w["q"] for w in windows if w["q"] is not None]
        logger.info(
            "earnings %s over %d windows (%d blocks): e min %.2f median %.2f, "
            "p min %.2f median %.2f, q min %s median %s",
            _NAME[key],
            len(windows),
            sum(w["blocks"] for w in windows),
            min(w["e"] for w in windows),
            statistics.median(w["e"] for w in windows),
            min(w["p"] for w in windows),
            statistics.median(w["p"] for w in windows),
            f"{min(qs):.2f}" if qs else "-",
            f"{statistics.median(qs):.2f}" if qs else "-",
        )


def _scenario(run: _Run, load: BackgroundLoad) -> int:
    """Runs the scenario. Returns how many load transfers were submitted
    before the joiner was ready."""
    shard = run.shard
    v1 = shard.node("validator1")
    epoch = LIVENESS_PROFILE_EPOCH_LENGTH

    # ── Hold at mixed stakes ────────────────────────────────────────────
    run.every("held", lambda r: r["localView"]["tipHeight"] >= _HOLD_HEIGHTS)
    assert set(run.tightest) == run.producers, "every producer's bucket is reported"

    # ── A flaps short of ejection ───────────────────────────────────────
    for i, depth in enumerate(_FLAP_DEPTHS, start=1):
        _flap(run, f"a_flap{i}", depth)
    for i in range(1, _DIPS + 1):
        _flap(run, f"a_dip{i}", None)

    # ── Join and leave; A silenced in the epoch before they take effect ──
    lfb = v1.last_finalized_block()
    joiner = shard.attach_joiner(VALIDATOR6_ID)
    joiner_ready_at = len(load.deploy_ids())
    wait_for_block_visible(joiner, lfb.blockInfo.blockHash, timeout=run.timeouts.finalization * 3)
    run.caught_up("joiner_synced", "validator6")
    submitted_before = run.epoch_start("epoch_start")
    bond_id = v1.pos.bond(VALIDATOR6_ID.private_key(), _JOINER_STAKE)
    v3 = shard.node("validator3")
    withdraw_id = v3.pos.withdraw(VALIDATOR3_ID.private_key())
    run.producers.discard(_LEAVER)
    takes_effect = run.epoch_start("next_epoch_start", after=submitted_before)
    assert takes_effect == submitted_before + epoch, (
        f"the bond and the withdrawal were submitted before the boundary at "
        f"{submitted_before}, but the next epoch start seen closes at {takes_effect}"
    )
    run.pause("validator4")
    run.producers.discard(_A)
    run.protected.discard(_A)

    # ── A is ejected by a claim the leaver votes on ─────────────────────
    claim, a_ejected, a_grace_end, record = _await_ejection(run, "a", _A)
    assert claim is None or _LEAVER in _stakes(claim["electorate"]), (
        f"the ejection claim against A opened after the leaver left: {claim}"
    )
    assert record["ejectionSnapshot"].get(_LEAVER) == _STAKE[_LEAVER], (
        f"A's ejection electorate holds the leaver: {record['ejectionSnapshot']}"
    )
    run.unpause("validator4")
    finalized_in = {}
    for name, node, deploy_id in (("bond", v1, bond_id), ("withdraw", v3, withdraw_id)):
        block_hash = assert_deploy_block_finalized_on_all_nodes(
            node, deploy_id, run.live(), run.timeouts.finalization * 3
        )
        result = node.pos.read_result(deploy_id, block_hash)
        assert result.success, f"the {name} failed: {result}"
        finalized_in[name] = node.get_block(block_hash).blockInfo.blockNumber
    logger.info(
        "the bond and the withdrawal, submitted before the boundary at %s and applied at %s: %s",
        submitted_before,
        takes_effect,
        finalized_in,
    )

    # ── The join and the leave take effect ──────────────────────────────
    joined = run.every(
        "joined",
        lambda r: (
            _stakes(r["finalizedState"]["bonds"]).get(_JOINER) == _JOINER_STAKE
            and _JOINER in r["finalizedState"]["activeValidators"]
        ),
    )
    assert _JOINER in run.contract(joined[0])["active"]
    run.protected.add(_JOINER)

    left = run.every(
        "left",
        lambda r: (
            _LEAVER not in _stakes(r["finalizedState"]["bonds"])
            and _LEAVER in _stakes(r["finalizedState"]["withdrawers"])
        ),
    )
    left_state = run.contract(left[0])
    assert _LEAVER in left_state["withdrawers"], (
        f"the leaver awaits payout: {left_state['withdrawers']}"
    )
    bond, quarantine_end = left_state["withdrawers"][_LEAVER]
    rewards = left_state["rewards"].get(_LEAVER, 0)

    # ── A's paid rejoin passes, with the leaver gone and B silent ───────
    # A's rejoin electorate is the one that ejected A, so it holds the
    # leaver, who has left without voting. The rejoin passes only because a
    # member that holds no seat and has not voted does not count.
    run.pause("validator5")
    run.reporters.remove("validator5")
    run.producers.discard(_B)
    run.protected.discard(_B)
    a_vault = _vault(VALIDATOR4_ID)
    a_before = run.balance(a_vault, left[0])
    full_cost = _rejoin(
        run,
        VALIDATOR4_ID,
        _FULL_TOPUP,
        a_grace_end,
        f"the bond and the withdrawal finalized in blocks {finalized_in} for the boundary "
        f"at {takes_effect}",
    )

    def a_reinstated(report: dict) -> bool:
        _require(
            _A in _stakes(report["finalizedState"]["bonds"]),
            f"A was slashed although every remaining voter could back its paid rejoin: "
            f"{_standing(report, _A)}",
        )
        return _A not in _ejected(report)

    reinstated = run.every("a_reinstated", a_reinstated)
    state = run.contract(reinstated[0])
    closed = [f for f in state["freezes"][_A].values() if f["to"] is not None]
    assert [f["topup"] for f in closed] == [_FULL_TOPUP], (
        f"the full rejoin closes A's freeze with its topup: {state['freezes'][_A]}"
    )
    assert state["bonds"].get(_A) == _STAKE[_A], "a rejoin topup does not change A's bond"
    assert a_before - run.balance(a_vault, reinstated[0]) == full_cost + _FULL_TOPUP, (
        "A pays the deploy's phlo and the full topup, nothing more"
    )
    run.frozen[_A] = (_STAKE[_A], float("inf"))
    run.protected.add(_A)

    # ── B is ejected, and its short rejoin is refused ───────────────────
    _, b_ejected, b_grace_end, _ = _await_ejection(run, "b", _B)
    b_vault = _vault(VALIDATOR5_ID)
    b_before = run.balance(b_vault, b_ejected[0])
    for report in run.reports():
        shortfall = next(
            int(s["amount"]) for s in report["decision"]["shortfall"] if s["validator"] == _B
        )
        assert shortfall > _SHORT_TOPUP * _PPM, (
            f"a reporter's view leaves B no shortfall for the short topup to miss: {shortfall}"
        )
    short_cost = _rejoin(run, VALIDATOR5_ID, _SHORT_TOPUP, b_grace_end)

    def b_refused(report: dict) -> bool:
        if _B not in _ejected(report) and not _claims(report, "rejoin", _B):
            standing = _standing(report, _B)
            _require(
                standing["stake"] is None,
                f"B was reinstated by a rejoin whose topup is below its shortfall: {standing}",
            )
            _require(False, f"B was slashed before its short rejoin was decided: {standing}")
        return not _claims(report, "rejoin", _B)

    refused = run.every("b_rejoin_refused", b_refused)
    state = run.contract(refused[0])
    assert _B not in state["pendingRejoins"], state["pendingRejoins"]
    assert all(f["to"] is None for f in state["freezes"][_B].values()), (
        f"a refused rejoin leaves B's freeze open: {state['freezes'][_B]}"
    )
    assert b_before - run.balance(b_vault, refused[0]) == short_cost, (
        "a refused rejoin takes only the deploy's phlo from B"
    )

    # ── B is slashed when its grace ends ────────────────────────────────
    coop = par_as_string(run.observer.pos.get_coop_vault()[1])
    coop_before = run.balance(coop, refused[0])
    slashed = run.every("b_slashed", lambda r: _B not in _stakes(r["finalizedState"]["bonds"]))
    state = run.contract(slashed[0])
    assert _B not in state["bonds"], f"B keeps stake after its grace: {state['bonds']}"
    assert run.balance(coop, slashed[0]) - coop_before == _STAKE[_B], (
        "the coop vault receives exactly B's stake"
    )
    del run.frozen[_B]

    # ── The joiner produces once it has recovered ───────────────────────
    # A new member recovers before it signs its first block, and its bucket
    # drains until then; it is held to the producers' rule from that block.
    # No grace is running here, so the wait costs no rejoin its margin.
    def joiner_proposed(reports: List[dict]) -> bool:
        tip = max(r["localView"]["tipHeight"] for r in reports)
        return any(
            b.sender.lower() == _JOINER.lower() and b.blockNumber <= tip
            for b in v1.get_blocks(depth=_MAX_BLOCKS_DEPTH)
        )

    run.step("joiner_proposed", joiner_proposed)
    run.every("joiner_full", lambda r: _full(_bucket(r, _JOINER)))
    run.producers.add(_JOINER)

    # ── The leaver is paid exactly its due when its quarantine ends ─────
    leaver_vault = _vault(VALIDATOR3_ID)
    leaver_before = run.balance(leaver_vault, left[0])

    def leaver_paid(report: dict) -> bool:
        state = report["finalizedState"]
        paid = _LEAVER not in _stakes(state["withdrawers"])
        _require(
            not paid or state["blockNumber"] >= quarantine_end,
            f"the leaver was paid by finalized block {state['blockNumber']}, before its "
            f"quarantine ends at {quarantine_end}",
        )
        return paid

    paid = run.every(
        "leaver_paid",
        leaver_paid,
        blocks=quarantine_end - left[0]["finalizedState"]["blockNumber"] + _STEP_BLOCKS,
    )
    assert _LEAVER not in run.contract(paid[0])["withdrawers"]
    last_held = run.observer.get_blocks_by_heights(quarantine_end - 1, quarantine_end - 1)
    assert last_held, f"the observer holds no block at height {quarantine_end - 1}"
    held_rewards = run.observer.pos.get_rewards(last_held[0].blockHash).get(_LEAVER, 0)
    assert held_rewards == rewards, (
        f"the leaver's rewards moved from {rewards} to {held_rewards} while it sat in quarantine"
    )
    assert run.balance(leaver_vault, paid[0]) - leaver_before == bond + rewards, (
        f"the leaver receives exactly its bond {bond} plus its rewards {rewards}"
    )

    # ── A holds once it produces again ──────────────────────────────────
    past = paid[0]["finalizedState"]["blockNumber"] + epoch
    final = run.every("a_holds", lambda r: r["finalizedState"]["blockNumber"] >= past)
    for report in final:
        bucket = _bucket(report, _A)
        assert bucket is not None and not bucket["drained"], (
            f"reinstated A, producing again, is drained: {bucket}"
        )
    return joiner_ready_at
