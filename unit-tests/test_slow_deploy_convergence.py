"""Exercise the slow-deploy partition without a clock or a live shard."""

import importlib
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration-tests"))
convergence = importlib.import_module("test.tests.shared.test_convergence")


@pytest.mark.parametrize("rust_log", [None, "error", "off", "info,casper=error", ""])
def test_convergence_shard_enables_warnings_and_restores_logging(monkeypatch, rust_log):
    if rust_log is None:
        monkeypatch.delenv("RUST_LOG", raising=False)
    else:
        monkeypatch.setenv("RUST_LOG", rust_log)
    created = Mock()
    inherited = []

    def create(*args):
        inherited.append(os.environ.get("RUST_LOG"))
        return created

    monkeypatch.setattr(convergence.Shard, "create", create)
    fixture = convergence.convergence_shard.__wrapped__(Mock(), Mock())
    try:
        assert next(fixture) is created
        assert inherited == ["info"]
        assert os.environ.get("RUST_LOG") == rust_log
    finally:
        fixture.close()
    created.destroy.assert_called_once_with()
    assert os.environ.get("RUST_LOG") == rust_log


@pytest.mark.parametrize("rust_log", [None, "error", "off", "info,casper=error", ""])
def test_convergence_shard_setup_failure_restores_logging(monkeypatch, rust_log):
    if rust_log is None:
        monkeypatch.delenv("RUST_LOG", raising=False)
    else:
        monkeypatch.setenv("RUST_LOG", rust_log)

    def create(*args):
        assert os.environ.get("RUST_LOG") == "info"
        raise RuntimeError("Shard setup failed")

    monkeypatch.setattr(convergence.Shard, "create", create)
    fixture = convergence.convergence_shard.__wrapped__(Mock(), Mock())
    with pytest.raises(RuntimeError, match="Shard setup failed"):
        next(fixture)
    assert os.environ.get("RUST_LOG") == rust_log


@pytest.fixture
def shard(monkeypatch):
    boot, v1, v2, v3, readonly = nodes = [Mock() for _ in range(5)]
    paused = set()
    for node in nodes:
        node.pause.side_effect = lambda n=node: paused.add(n)
        node.unpause.side_effect = lambda n=node: paused.remove(n)

    slow = SimpleNamespace(
        blockHash="slow", blockNumber=11, sender=convergence.VALIDATOR1_ID.public_hex
    )
    peer = SimpleNamespace(
        blockHash="peer", blockNumber=12, sender=convergence.VALIDATOR2_ID.public_hex
    )
    limit = convergence.MAX_PHLO_LIMIT
    deploy = SimpleNamespace(sig="ab" * 64, errored=True, cost=limit, phloLimit=limit)
    v1.deploy_string.return_value = deploy.sig
    v1.get_block.return_value = SimpleNamespace(deploys=[deploy])
    v1.logs.return_value = (
        f"Deploy ({'ab' * 10}...{'ab' * 10}) errors: Computation ran out of phlogistons."
    )
    v2.deploy_string.return_value = "marker"
    v2.get_blocks_by_heights.return_value = [peer]

    def stop_v1():
        # The handoff must include a moment when nobody can serve a block.
        assert paused == {boot, v2, v3, readonly}
        paused.add(v1)

    v1.pause.side_effect = stop_v1

    def included(node, deploy_id, timeout):
        if node is v1:
            assert paused == {boot, v2, v3, readonly}
            assert deploy_id == deploy.sig
            return slow
        assert node is v2 and deploy_id == "marker"
        assert paused == {v1}
        return peer

    monkeypatch.setattr(convergence, "wait_for_deploy_included", included)
    yield SimpleNamespace(
        all_nodes=nodes, validators=[v1, v2, v3], slow=slow, peer=peer, deploy=deploy
    )
    assert not paused


def test_immediate_inclusion_still_requires_a_fresh_competing_block(shard):
    v1, v2, v3 = shard.validators
    assert convergence._fork_with_slow_deploy(shard, 1) == (shard.slow, shard.peer)
    assert v1.deploy_string.call_args.kwargs["phlo_limit"] == convergence.MAX_PHLO_LIMIT
    assert v2.deploy_string.call_args.kwargs["valid_after_block_no"] == 10
    v3.deploy_string.assert_called_once()
    v2.get_blocks_by_heights.assert_called_once_with(11, 12)


def test_full_cost_and_another_deploy_exhausting_phlo_are_insufficient(shard, monkeypatch):
    v1, _, _ = shard.validators
    warning = v1.logs.return_value
    v1.logs.return_value = (
        warning.replace("ab", "cd") + "\n" + warning.replace("ran out of phlogistons", "failed")
    )
    # Probe the real log matcher without waiting out the integration timeout.
    match = convergence.wait_for_log_match
    monkeypatch.setattr(
        convergence, "wait_for_log_match", lambda node, pattern, timeout: match(node, pattern, 0, 0)
    )
    with pytest.raises(TimeoutError, match="phlogistons"):
        convergence._fork_with_slow_deploy(shard, 1)


@pytest.mark.parametrize("failure", ["partial_pause", "slow_rpc", "peer_rpc"])
def test_rpc_failure_resumes_every_paused_node(shard, failure):
    v1, v2, _ = shard.validators
    operation = {
        "partial_pause": shard.all_nodes[-1].pause,
        "slow_rpc": v1.get_block,
        "peer_rpc": v2.get_blocks_by_heights,
    }[failure]
    operation.side_effect = RuntimeError("RPC failed")
    with pytest.raises(RuntimeError, match="RPC failed"):
        convergence._fork_with_slow_deploy(shard, 1)


@pytest.mark.parametrize("failure", ["partial_cost", "too_low", "leaked", "stale"])
def test_invalid_fork_evidence_fails_and_resumes_nodes(shard, failure):
    _, v2, _ = shard.validators
    if failure == "partial_cost":
        shard.deploy.cost -= 1
    elif failure == "too_low":
        shard.peer.blockNumber = 10
    elif failure == "leaked":
        v2.get_blocks_by_heights.return_value = [shard.slow, shard.peer]
    else:
        v2.get_blocks_by_heights.return_value = [SimpleNamespace(blockHash="old")]
    with pytest.raises(AssertionError):
        convergence._fork_with_slow_deploy(shard, 1)
