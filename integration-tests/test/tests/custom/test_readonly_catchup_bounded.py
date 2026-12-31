"""A readonly observer catching up keeps its API responsive and its memory bounded.

A 40-block history is built on a single-finalizer shard, then a fresh observer is
attached and must converge to the shard's canonical state while its `/api/status`
keeps answering and its resident memory stays under the ceiling shared with the
overload regression. Converging by wedging the API or ballooning memory is not
converging.

An observer that falls behind while running must also catch up when its peers'
block-store GC has deleted the bodies it would request: it syncs the finalized
state again in the same process instead of requesting pruned blocks forever.
"""

import threading
import time

import pytest
import requests

from ...infra.config import deterministic_history_shard_config, minimum_quarantine
from ...infra.keys import VALIDATOR1_ID
from ...infra.log_events import marker
from ...infra.polling import (
    poll_until,
    propose_until_included,
    wait_for_block_visible,
    wait_for_lfb_at_least,
    wait_for_node_running,
)
from ...infra.resource_monitor import OBSERVER_MEMORY_CEILING_MB, sample_peak_memory_mb
from ...infra.shard import Shard

pytestmark = [
    pytest.mark.xdist_group("custom"),
    pytest.mark.requires_node_capabilities("readonly-observer-api-catchup"),
]

# Unscaled seconds the observer is allowed to take to issue a /api/status
# response. Run through timeouts.custom_float so --timeout-scale reaches it; this
# value is both the request deadline and the bound being asserted, so scaling it
# widens both together, which is what a slow runner needs.
_PROBE_BUDGET = 2.0

# Unscaled budget for the post-catch-up exploratory query, passed through
# timeouts.custom() so --timeout-scale reaches it.
_QUERY_HTTP_BUDGET = 15

# Floor on the share of probes answered inside the budget. A share rather than a
# count, so it does not depend on how long catch-up happens to take.
_MIN_RESPONSIVE_SHARE = 0.95

# Floor on probes completed, so a catch-up too short to sample says so rather
# than passing on one lucky reading. Kept at the original bar: probes only start
# landing once the observer answers at all, and nothing establishes how wide that
# window is. At counts this low the share below effectively requires every probe
# to be in budget.
_MIN_PROBES = 5

# Retention parameters of the GC shard. Block-store GC deletes bodies more than
# the retention window (`max-parent-depth + max(deploy-lifespan, epoch-length)`)
# plus `mergeable-channels-gc-depth-buffer` below its anchor; the depth buffer
# keeps the node default of 10.
_GC_MAX_PARENT_DEPTH = 10
_GC_DEPLOY_LIFESPAN = 20
_GC_EPOCH_LENGTH = 20
_GC_HORIZON = _GC_MAX_PARENT_DEPTH + max(_GC_DEPLOY_LIFESPAN, _GC_EPOCH_LENGTH) + 10

# Blocks proposed past the horizon while the observer is paused, so the first
# block it lacks is deleted with room to spare.
_BLOCKS_PAST_HORIZON = 20

# Unscaled budgets, via the timeouts fixture: for the source's GC to delete the
# first block the observer lacks, and for the observer to report that a peer
# answered a request with a pruned body.
_GC_PASS_BUDGET = 60
_PRUNED_RESPONSE_BUDGET = 120

# How `show_block` reports a body the node's block-store GC has deleted.
_PRUNED_BODY = "is below this node's prune floor"


@pytest.fixture(scope="module")
def deep_shard(provider, timeouts):
    shard = Shard.create(provider, deterministic_history_shard_config(), timeouts)
    yield shard
    shard.destroy()


@pytest.fixture(scope="module")
def gc_shard(provider, timeouts):
    config = deterministic_history_shard_config(
        global_cli_options={
            "--max-parent-depth": str(_GC_MAX_PARENT_DEPTH),
            "--deploy-lifespan": str(_GC_DEPLOY_LIFESPAN),
            "--epoch-length": str(_GC_EPOCH_LENGTH),
            "--quarantine-length": str(minimum_quarantine(_GC_EPOCH_LENGTH, _GC_DEPLOY_LIFESPAN)),
            "--mergeable-channels-gc-interval": "2seconds",
        }
    )
    shard = Shard.create(provider, config, timeouts)
    yield shard
    shard.destroy()


def _propose_history(source, blocks: int, timeouts) -> list:
    """Propose ``blocks`` blocks on ``source``, each carrying one deploy."""
    history = []
    for index in range(blocks):
        valid_after = max(
            0,
            source.last_finalized_block().blockInfo.blockNumber - 1,
        )
        deploy_id = source.deploy_string(
            f"new ch in {{ ch!({index}) | for (_ <- ch) {{ Nil }} }}",
            VALIDATOR1_ID.private_key(),
            valid_after_block_no=valid_after,
        )
        history.append(
            propose_until_included(
                source,
                deploy_id,
                timeout=timeouts.custom(120),
            )
        )
    assert len(set(history)) == blocks
    return history


def _body_pruned(node, block_hash: str) -> bool:
    """Whether ``node``'s block-store GC has deleted ``block_hash``'s body."""
    try:
        node.get_block(block_hash)
    except Exception as err:
        if _PRUNED_BODY in str(err):
            return True
        raise
    return False


def test_readonly_catchup_parallelism_keeps_api_responsive(
    deep_shard, timeouts, readonly_history_blocks
) -> None:
    """The observer reaches canonical state with its API answering and memory bounded."""
    source = deep_shard.node("validator1")
    history_blocks = readonly_history_blocks
    baseline = source.last_finalized_block().blockInfo.blockNumber
    _propose_history(source, history_blocks, timeouts)
    wait_for_lfb_at_least(
        source,
        baseline + history_blocks,
        timeout=timeouts.finalization * 2,
    )
    target = source.last_finalized_block().blockInfo

    with deep_shard.add_observer(wait_running=False) as observer:
        stop = threading.Event()
        latencies: list = []
        over_budget: list = []
        memory_samples: list = []

        probe_budget = timeouts.custom_float(_PROBE_BUDGET)

        def probe_status() -> None:
            """Sample ``/api/status``, recording blown budgets as well as fast replies.

            ``requests``' timeout bounds how long the observer may take to ISSUE a
            response, so a stalled probe raises rather than returning a large
            latency. Those have to be counted, not dropped: they are the whole
            signal that catch-up is starving the read API, and discarding them
            leaves a bound on ``max(latencies)`` that cannot fail.

            Connection errors before the observer has ever answered are startup,
            not latency, and are ignored.
            """
            url = f"{observer.http_url}/api/status"
            while not stop.is_set():
                started = time.monotonic()
                try:
                    response = requests.get(url, timeout=probe_budget)
                    if response.status_code == 200:
                        latencies.append(time.monotonic() - started)
                    else:
                        over_budget.append(f"HTTP {response.status_code}")
                except requests.Timeout:
                    over_budget.append(f"no response within {probe_budget}s")
                except requests.RequestException as err:
                    if latencies or over_budget:
                        over_budget.append(type(err).__name__)
                stop.wait(0.1)

        threads = [
            threading.Thread(target=probe_status, daemon=True),
            threading.Thread(
                target=sample_peak_memory_mb,
                args=(observer, stop, memory_samples),
                daemon=True,
            ),
        ]
        for thread in threads:
            thread.start()

        try:
            wait_for_node_running(
                get_logs=observer.logs,
                is_running=observer.is_running,
                node_name=observer.name,
                timeout=timeouts.node_startup,
                status_url=f"{observer.http_url}/api/status",
            )
            wait_for_lfb_at_least(
                observer,
                target.blockNumber,
                timeout=timeouts.node_startup,
            )
            wait_for_block_visible(
                observer,
                target.blockHash,
                timeout=timeouts.deploy_inclusion * 3,
            )
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=timeouts.custom(5))

        probes = len(latencies) + len(over_budget)
        assert probes >= _MIN_PROBES, f"only {probes} status probes completed"
        responsive_share = len(latencies) / probes
        assert responsive_share >= _MIN_RESPONSIVE_SHARE, (
            f"observer answered /api/status inside {probe_budget}s for only "
            f"{responsive_share:.0%} of {probes} probes during catch-up "
            f"(floor {_MIN_RESPONSIVE_SHARE:.0%}); {len(over_budget)} exceeded it, "
            f"first few: {over_budget[:3]}"
        )
        assert memory_samples, "observer resource usage was never available"
        assert max(memory_samples) < OBSERVER_MEMORY_CEILING_MB

        observer_view = observer.get_block(target.blockHash)
        assert observer_view.blockInfo.postStateHash == target.postStateHash
        # api_post raises on any non-2xx, so reaching the next line IS the
        # assertion that the observer serves reads again after catching up.
        observer.api_post(
            "/explore-deploy",
            {"term": "new x in { x!(1) }"},
            timeout=timeouts.custom(_QUERY_HTTP_BUDGET),
        )


@pytest.mark.requires_node_capabilities("below-horizon-state-sync")
def test_an_observer_left_behind_by_block_store_gc_syncs_state_again_without_a_restart(
    gc_shard, timeouts
) -> None:
    """An observer paused past its peers' block-store GC horizon catches up in-process."""
    source = gc_shard.node("validator1")
    with gc_shard.add_observer() as observer:
        wait_for_lfb_at_least(
            observer,
            source.last_finalized_block().blockInfo.blockNumber,
            timeout=timeouts.node_startup,
        )
        syncs_before = observer.logs().count(marker("TransitionedToRunning"))

        observer.pause()
        try:
            missed = _propose_history(source, _GC_HORIZON + _BLOCKS_PAST_HORIZON, timeouts)
            poll_until(
                lambda: True if _body_pruned(source, missed[0]) else None,
                timeout=timeouts.custom(_GC_PASS_BUDGET),
                description="the source's block-store GC deleting the first block the observer lacks",
            )
        finally:
            observer.unpause()

        _propose_history(source, 1, timeouts)
        target = source.last_finalized_block().blockInfo

        poll_until(
            lambda: True if marker("BelowPruneHorizon") in observer.logs() else None,
            timeout=timeouts.custom(_PRUNED_RESPONSE_BUDGET),
            description="a peer answering the observer's block request with a pruned body",
        )
        wait_for_lfb_at_least(
            observer,
            target.blockNumber,
            timeout=timeouts.node_startup,
        )
        wait_for_block_visible(
            observer,
            target.blockHash,
            timeout=timeouts.deploy_inclusion * 3,
        )

        assert observer.logs().count(marker("TransitionedToRunning")) > syncs_before, (
            "the observer caught up without syncing the finalized state again"
        )
        observer_view = observer.get_block(target.blockHash)
        assert observer_view.blockInfo.postStateHash == target.postStateHash
