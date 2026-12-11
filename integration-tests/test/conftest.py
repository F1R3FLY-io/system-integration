"""Integration test fixtures.

This file contains ONLY pytest hooks and fixture definitions.
All infrastructure logic lives in infra/ modules.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# Disable gRPC's pthread_atfork handlers before the gRPC C-core loads (pulled in
# transitively by the .infra imports below via pyf1r3fly.client). The test
# process forks to spawn node subprocesses while gRPC channels are live on
# worker threads; with fork support enabled (the grpcio default) every fork
# emits a "fork_posix.cc ... skipping fork() handlers" warning. The children
# exec the node binary immediately and never use the Python gRPC stack, so fork
# support buys nothing here. setdefault leaves an explicit shell override intact.
os.environ.setdefault("GRPC_ENABLE_FORK_SUPPORT", "0")

import pytest  # type: ignore[import-not-found]

from .infra.cleanup import DockerCleanupRegistry
from .infra.config import NodeConf, ResourcePaths, ShardConfig, TimeoutConfig
from .infra.inventory import InventoryError, ShardInventory
from .infra.keys import VALIDATOR1_ID, VALIDATOR2_ID, VALIDATOR3_ID
from .infra.node import Node
from .infra.node_capabilities import (
    missing_node_capabilities,
    required_node_capabilities,
    validate_node_capabilities,
)
from .infra.ports import PortAllocator
from .infra.protocol import (
    PROTOCOL_VERSION_ENV,
    activation_warning_summary,
    configured_protocol_version,
    parse_protocol_version,
)
from .infra.providers.docker import DockerProvider
from .infra.shard import Shard
from .infra.timeouts import TimeoutHierarchy

# ── Hooks ────────────────────────────────────────────────────────────

_NODE_CAPABILITIES = pytest.StashKey[frozenset[str]]()
_PROTOCOL_VERSION = pytest.StashKey[int]()
# The protocol conf/rust.conf sets. A test without a ``protocol_version``
# marker is written for it: the shared suite runs on the base configs.
_BASE_PROTOCOL_VERSION = pytest.StashKey[int]()


def pytest_addoption(parser):
    group = parser.getgroup("f1r3fly", "F1R3FLY test framework options")
    group.addoption(
        "--startup-timeout",
        type=int,
        default=None,
        help="Override max seconds for a node to reach Running state. "
        "Default comes from TimeoutConfig.node_startup (currently 300s) "
        "— the dataclass is the single source of truth.",
    )
    group.addoption(
        "--timeout-scale",
        type=float,
        default=None,
        help="Override timeout scale multiplier. Default comes from "
        "TimeoutConfig.scale (currently 1.0). Use 1.5 on slow CI runners.",
    )
    group.addoption(
        "--skip-setup",
        action="store_true",
        default=False,
        help="Skip shard creation (assume already running). Requires --session-id.",
    )
    group.addoption(
        "--session-id",
        action="store",
        default=None,
        help="Session ID of an existing shard to adopt "
        "(for --skip-setup; printed by --keep-running runs)",
    )
    group.addoption(
        "--keep-running",
        action="store_true",
        default=False,
        help="Don't tear down shard after tests",
    )
    group.addoption(
        "--keep-on-failure",
        action="store_true",
        default=False,
        help="Tear down shards for passing tests, but PRESERVE the shard of a "
        "failing test for inspection. Unlike --keep-running (which keeps every "
        "shard and reintroduces the host-load accumulation that causes "
        "flakiness), this keeps the host clean on the happy path. Designed to "
        "pair with -x. Run `shardctl test-reset` to clean up a preserved shard.",
    )
    group.addoption(
        "--monitor",
        action="store_true",
        default=False,
        help="Enable resource monitoring (logs peak memory/CPU per container)",
    )
    group.addoption(
        "--rss-ceiling-mb",
        action="store",
        type=int,
        default=None,
        help="Kill nodes + fail the run if total node RSS exceeds this (MB) "
        "for 2 consecutive samples, protecting the host from swap-thrash/"
        "freeze. Always active; --monitor only adds the CSV + /metrics "
        "output. 0 disables. Default: half the host's total RAM, floor 5000 "
        "(5000 if total RAM is unreadable). Guards THIS session's nodes only; "
        "the aggregate of concurrent sessions on one host is guarded by "
        "--host-free-floor-mb. (subprocess provider: enforced by an "
        "out-of-process guardian that survives a freeze.)",
    )
    group.addoption(
        "--host-free-floor-mb",
        action="store",
        type=int,
        default=2000,
        help="Kill nodes + fail the run if host AVAILABLE RAM drops below this "
        "(MB) for 2 consecutive samples — catches swap-thrash the resident-RSS "
        "ceiling is blind to. Subprocess provider only. 0 disables. Default 2000.",
    )
    group.addoption(
        "--host-load-factor",
        action="store",
        type=float,
        default=8.0,
        help="Kill nodes + fail the run if 1-min load average exceeds this "
        "factor times the core count for 2 consecutive samples — catches a "
        "CPU-saturation freeze. Subprocess provider only. 0 disables. Default 8.0.",
    )
    group.addoption(
        "--readonly-history-blocks",
        action="store",
        type=int,
        default=40,
        help="Number of blocks of history to build before attaching the observer "
        "in the readonly catch-up regression. Raise it to make catch-up deeper; "
        "each block costs one propose round trip.",
    )
    group.addoption(
        "--provider",
        action="store",
        default="docker",
        choices=["docker", "subprocess", "remote"],
        help="Infrastructure backend: 'docker' (default) spawns nodes as "
        "containers; 'subprocess' spawns the locally-built node binary "
        "directly on the host (set F1R3FLY_NODE_BINARY or build "
        "services/f1r3node-rust first); 'remote' adopts an existing shard "
        "described by --inventory and never starts, stops or changes a node "
        "(requires --skip-setup --session-id <inventory shard>).",
    )
    group.addoption(
        "--inventory",
        action="store",
        default=None,
        metavar="PATH",
        help="YAML inventory of the existing shard for --provider=remote: its "
        "nodes' addresses and roles, and the funded deployer keys that sign "
        "load deploys. Format in integration-tests/test/infra/inventory.py.",
    )
    group.addoption(
        "--node-capability",
        action="append",
        default=None,
        metavar="NAME",
        help="Declare a capability implemented by the node under test. Repeat "
        "for multiple capabilities; capability-gated regressions skip unless "
        "all of their requirements are declared.",
    )
    group.addoption(
        "--protocol-version",
        action="store",
        default=None,
        metavar="N",
        help="Casper protocol version the session's nodes run, set at genesis. "
        f"Default: ${PROTOCOL_VERSION_ENV}, else the version conf/rust.conf sets. "
        "Another version runs the nodes from per-session copies of the node "
        "configs with only protocol-version changed. Each node must report the "
        "version when it starts, or the test fails. Tests written for another "
        "protocol (the protocol_version marker; unmarked tests are protocol 1) "
        "are deselected.",
    )
    group.addoption(
        "--run-all-node-capability-tests",
        action="store_true",
        default=False,
        help="Run every capability-gated regression even when the node capability "
        "manifest does not declare its requirements. Intended for full-suite gates.",
    )


def pytest_configure(config):
    """Validate option combinations before any test runs."""
    if config.getoption("--skip-setup") and not config.getoption("--session-id"):
        raise pytest.UsageError(
            "--skip-setup requires --session-id <id>. "
            "The session ID is printed by a prior `shardctl test --keep-running` run."
        )

    remote = config.getoption("--provider") == "remote"
    if remote and not (config.getoption("--inventory") and config.getoption("--skip-setup")):
        raise pytest.UsageError(
            "--provider=remote adopts an existing shard: it requires --inventory <path> "
            "and --skip-setup --session-id <the inventory's shard>."
        )
    if config.getoption("--inventory") and not remote:
        raise pytest.UsageError("--inventory applies only to --provider=remote.")

    if config.getoption("--readonly-history-blocks") <= 0:
        raise pytest.UsageError("--readonly-history-blocks must be a positive integer")

    try:
        config.stash[_BASE_PROTOCOL_VERSION] = _base_protocol_version()
        config.stash[_PROTOCOL_VERSION] = _session_protocol_version(
            config, config.stash[_BASE_PROTOCOL_VERSION]
        )
    except (OSError, ValueError) as exc:
        raise pytest.UsageError(str(exc)) from exc

    try:
        config.stash[_NODE_CAPABILITIES] = validate_node_capabilities(
            config.getoption("--node-capability") or (), source="--node-capability"
        )
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from exc


def _base_protocol_version() -> int:
    """The protocol version the base shard config (conf/rust.conf) sets."""
    rust_conf = Path(__file__).resolve().parents[2] / "conf" / "rust.conf"
    return configured_protocol_version(rust_conf.read_text(encoding="utf-8"), str(rust_conf))


def _session_protocol_version(config, base: int) -> int:
    """``--protocol-version``, else ``$F1R3FLY_PROTOCOL_VERSION``, else
    ``base``."""
    option = config.getoption("--protocol-version")
    if option is not None:
        return parse_protocol_version(option, "--protocol-version")
    env = os.environ.get(PROTOCOL_VERSION_ENV)
    if env:
        return parse_protocol_version(env, PROTOCOL_VERSION_ENV)
    return base


def _written_for(item, base: int) -> frozenset[int]:
    """The protocol versions a test is written for: its ``protocol_version``
    marker, else ``base``."""
    markers = tuple(item.iter_markers("protocol_version"))
    if not markers:
        return frozenset({base})
    versions = set()
    for marker in markers:
        if marker.kwargs or not marker.args:
            raise pytest.UsageError(
                f"{item.nodeid}: protocol_version takes one or more version numbers"
            )
        for version in marker.args:
            if not isinstance(version, int) or isinstance(version, bool) or version < 1:
                raise pytest.UsageError(
                    f"{item.nodeid}: protocol_version takes positive integers, got {version!r}"
                )
            versions.add(version)
    return frozenset(versions)


def _opted_in(item) -> bool:
    for marker in item.iter_markers("opt_in"):
        env_var, *rest = marker.args
        value = rest[0] if rest else marker.kwargs.get("value")
        actual = os.environ.get(env_var)
        if not (actual == value if value is not None else actual):
            return False
    return True


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    """Deselect opt-in tests and tests written for another protocol, order
    isolated shards first and gate node-capability regressions.

    Selection by protocol deselects and never skips: the soak preflight
    fails any run that skips a test.

    ``trylast`` so this runs after other plugins' collection hooks and
    the isolated-first ordering is not silently undone by them.
    """
    protocol = config.stash[_PROTOCOL_VERSION]
    base = config.stash[_BASE_PROTOCOL_VERSION]

    def selected(item) -> bool:
        return _opted_in(item) and protocol in _written_for(item, base)

    deselected = [item for item in items if not selected(item)]
    if deselected:
        items[:] = [item for item in items if selected(item)]
        config.hook.pytest_deselected(items=deselected)

    isolated = [item for item in items if tuple(item.iter_markers("isolated_shard"))]
    if isolated:
        isolated_set = set(isolated)
        items[:] = isolated + [item for item in items if item not in isolated_set]

    if config.getoption("--provider") == "remote":
        not_remote = pytest.mark.skip(
            reason="not marked remote_shard: unsafe against an adopted shard"
        )
        for item in items:
            if not tuple(item.iter_markers("remote_shard")):
                item.add_marker(not_remote)

    available = config.stash[_NODE_CAPABILITIES]
    run_all = config.getoption("--run-all-node-capability-tests")
    for item in items:
        markers = tuple(item.iter_markers("requires_node_capabilities"))
        if not markers:
            continue
        if any(marker.kwargs for marker in markers):
            raise pytest.UsageError(
                "requires_node_capabilities accepts positional capability names only"
            )
        try:
            required = required_node_capabilities(
                (marker.args for marker in markers),
                source=f"{item.nodeid} requires_node_capabilities marker",
            )
        except ValueError as exc:
            raise pytest.UsageError(str(exc)) from exc
        missing = missing_node_capabilities(required, available)
        if missing and not run_all:
            item.add_marker(
                pytest.mark.skip(
                    reason="node under test lacks required capabilities: " + ", ".join(missing)
                )
            )


def _stale_cleanup_for_provider(provider_choice: str) -> None:
    """Dispatch stale-session cleanup to the right provider.

    Each provider owns its own resource-discovery logic; the conftest hook
    just routes by `--provider`. This is the only place provider awareness
    leaks into the conftest hook layer.
    """
    if provider_choice == "docker":
        DockerCleanupRegistry.cleanup_stale_sessions()
    elif provider_choice == "subprocess":
        from .infra.providers.subprocess import SubprocessProvider

        SubprocessProvider.cleanup_stale_sessions()
    elif provider_choice == "remote":
        # An adopted shard is never the harness's to clean up.
        pass
    else:
        # Unknown provider — silently skip rather than crash session start.
        pass


def pytest_sessionstart(session):
    """Clean up stale resources from crashed sessions.

    Runs only on the xdist controller (or in non-xdist runs). Workers
    inherit a clean slate from this single sweep before any test starts
    — running the scan in each worker would race with peers mid-test
    and risk classifying their transiently-exited containers as stale.
    """
    if hasattr(session.config, "workerinput"):
        return
    choice = session.config.getoption("--provider", default="docker")
    _stale_cleanup_for_provider(choice)


# ── Session-scoped fixtures ──────────────────────────────────────────


@pytest.fixture(scope="session")
def session_id() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture(scope="session")
def timeout_config(request) -> TimeoutConfig:
    # CLI options are overrides, not defaults. None → use the
    # TimeoutConfig dataclass default. This keeps the dataclass as
    # the single source of truth.
    overrides = {}
    startup = request.config.getoption("--startup-timeout")
    if startup is not None:
        overrides["node_startup"] = startup
    scale = request.config.getoption("--timeout-scale")
    if scale is not None:
        overrides["scale"] = scale
    return TimeoutConfig(**overrides)


@pytest.fixture(scope="session")
def timeouts(timeout_config) -> TimeoutHierarchy:
    return TimeoutHierarchy(timeout_config)


@pytest.fixture(scope="session")
def port_allocator(request) -> PortAllocator:
    # Without xdist, concurrent standalone pytest processes on one host would
    # all allocate from the same base and race between the bind probe and the
    # node's actual bind. F1R3FLY_PORT_WORKER=gwN gives such a process the same
    # disjoint 500-port range an xdist worker gwN would get.
    worker_id = getattr(request.config, "workerinput", {}).get("workerid", "") or os.environ.get(
        "F1R3FLY_PORT_WORKER", ""
    )
    return PortAllocator(worker_id=worker_id)


@pytest.fixture(scope="session")
def node_conf() -> NodeConf:
    """Effective node configuration parsed from defaults.conf + rust.conf."""
    return NodeConf.resolve()


@pytest.fixture(scope="session")
def protocol_version(request) -> int:
    """Casper protocol version the session's nodes run."""
    return request.config.stash[_PROTOCOL_VERSION]


@pytest.fixture(scope="session")
def resource_paths(protocol_version) -> ResourcePaths:
    return ResourcePaths.resolve(protocol_version)


@pytest.fixture(scope="session")
def readonly_history_blocks(request) -> int:
    """Blocks of history to build before attaching the catch-up observer."""
    return request.config.getoption("--readonly-history-blocks")


@pytest.fixture(scope="session")
def remote_inventory(request) -> Optional[ShardInventory]:
    """The adopted shard's inventory under ``--provider=remote``, else None."""
    path = request.config.getoption("--inventory")
    if path is None:
        return None
    try:
        return ShardInventory.load(Path(path))
    except InventoryError as exc:
        raise pytest.UsageError(str(exc)) from exc


@pytest.fixture(scope="session")
def provider(request, port_allocator, session_id, timeouts, resource_paths, remote_inventory):
    """Construct the chosen Provider (Docker or Subprocess).

    Each provider owns its own resource lifecycle. For Docker, a
    `DockerCleanupRegistry` is created inline and passed in. For Subprocess,
    the provider tracks PIDs and data dirs internally; no shared registry.

    Yields the provider; calls `cleanup_all()` on teardown unless
    `--keep-running` is set.
    """
    choice = request.config.getoption("--provider")
    keep = request.config.getoption("--keep-running")
    keep_on_failure = request.config.getoption("--keep-on-failure")

    if keep:
        logging.warning(
            "Session %s started with --keep-running. "
            "To reuse this shard: `pytest --skip-setup --session-id %s`",
            session_id,
            session_id,
        )
    elif keep_on_failure:
        logging.info(
            "Session %s started with --keep-on-failure: a failing test's shard "
            "is preserved for inspection; passing tests tear down normally.",
            session_id,
        )

    if choice == "docker":
        registry = DockerCleanupRegistry(
            session_id, keep_running=keep, keep_on_failure=keep_on_failure
        )
        prov = DockerProvider(
            port_allocator=port_allocator,
            registry=registry,
            timeouts=timeouts,
            paths=resource_paths,
        )
    elif choice == "subprocess":
        from .infra.providers.subprocess import SubprocessProvider

        prov = SubprocessProvider(
            port_allocator=port_allocator,
            session_id=session_id,
            keep_running=keep,
            keep_on_failure=keep_on_failure,
            timeouts=timeouts,
            paths=resource_paths,
        )
    elif choice == "remote":
        from .infra.providers.remote import RemoteProvider

        prov = RemoteProvider(remote_inventory)
    else:
        raise pytest.UsageError(f"unknown --provider: {choice!r}")

    yield prov
    prov.cleanup_all()


# ── Shared shard fixtures ───────────────────────────────────────────


@pytest.fixture(scope="session")
def shared_shard(request, provider, timeouts, protocol_version) -> Iterator[Shard]:
    """Session-scoped 3-validator shard (boot + v1 + v2 + v3).

    Used by tests that need a pre-running shard. Tests that modify
    the shard (crash nodes, deplete wallets) should create their own
    via ``provider.create_shard()`` instead.

    Seeds vaults for VALIDATOR4_ID and VALIDATOR5_ID at genesis. Existing
    tests do not depend on these wallets being absent; bonding tests
    (`tests/shared/test_bonding_validators.py`) add the joiners mid-session
    and the bond deploys are signed by V4 / V5 keys, which require their
    vaults to exist for phlo + stake.

    With ``--skip-setup --session-id <id>``, adopts an existing shard
    from a previous ``--keep-running`` run instead of creating a fresh one.
    """
    from .infra.keys import VALIDATOR4_ID, VALIDATOR5_ID

    joiner_balance = 50_000_000_000_000_000
    extra_wallets = [
        (
            ident.private_key().get_public_key().get_vault_address(),
            joiner_balance,
        )
        for ident in (VALIDATOR4_ID, VALIDATOR5_ID)
    ]
    config = ShardConfig(
        bonds=[
            (VALIDATOR1_ID, 100),
            (VALIDATOR2_ID, 100),
            (VALIDATOR3_ID, 100),
        ],
        heartbeat=True,
        include_readonly=True,
        extra_wallets=extra_wallets,
        # Bonding tests on this shard wait for a joiner to activate at an epoch
        # boundary, so the shard needs a short epoch. conf/rust.conf carries a
        # longer one for the suites that never bond, where a PoS closeBlock
        # every few blocks is pure overhead — set it explicitly here rather
        # than inheriting, so the two cannot drift.
        global_cli_options={"--epoch-length": "4", "--quarantine-length": "10"},
    )

    if request.config.getoption("--skip-setup"):
        adopted_id = request.config.getoption("--session-id")
        handles = provider.adopt_session(adopted_id)
        shard = Shard.from_handles(provider, handles, config, timeouts, protocol_version)
        yield shard
        shard.destroy()  # no-op for adopted shards
        return

    shard = Shard.create(provider, config, timeouts)
    yield shard
    shard.destroy()  # no-ops if provider.keep_running


# ── Convenience fixtures for shared shard nodes ──────────────────────


@pytest.fixture(scope="session")
def boot_node(shared_shard) -> Node:
    return shared_shard.boot


@pytest.fixture(scope="session")
def validator1_node(shared_shard) -> Node:
    return shared_shard.node("validator1")


@pytest.fixture(scope="session")
def validator2_node(shared_shard) -> Node:
    return shared_shard.node("validator2")


@pytest.fixture(scope="session")
def validator3_node(shared_shard) -> Node:
    return shared_shard.node("validator3")


@pytest.fixture(scope="session")
def readonly_node(shared_shard) -> Node:
    return shared_shard.readonly


@pytest.fixture(scope="session")
def validator_nodes(shared_shard) -> list:
    return shared_shard.validators


@pytest.fixture(scope="session")
def all_nodes(shared_shard) -> list:
    return shared_shard.all_nodes


# ── Shared shard health check ───────────────────────────────────────


@pytest.fixture(autouse=True)
def _shared_shard_health_check(request):
    """Fail-fast skip if a prior test left ``shared_shard`` in a broken state.

    Only fires for tests that depend on ``shared_shard`` (directly or
    via convenience fixtures like ``boot_node``, ``validator1_node``,
    etc. — pytest's transitive fixture closure handles that). No-op
    for standalone and custom-shard tests.

    Catches the cascading-shared-shard pattern: when one test
    destabilizes a shard node, every subsequent test on the same xdist
    worker that uses ``shared_shard`` would otherwise wait up to 450s
    in ``wait_for_node_running`` (or longer in block-visibility polls)
    before its own assertion times out. This guard surfaces that
    condition in milliseconds via ``is_running()`` on each node,
    issuing a SKIP (not a FAIL) so the cascade-causing test stays the
    visible failure in PR signal.

    Out of scope: custom-shard cascade (each test creates its own
    custom shard; failures there are usually environmental
    worker-degradation, not shared-fixture state).
    """
    if "shared_shard" not in request.fixturenames:
        yield
        return

    shard = request.getfixturevalue("shared_shard")
    not_running = [n for n in shard.all_nodes if not n.is_running()]
    if not_running:
        names = ", ".join(n.name for n in not_running)
        pytest.skip(
            f"shared_shard pre-test health check failed: nodes not "
            f"running ({names}). A prior test in this xdist worker's "
            f"queue destabilized the shared shard. The cascade-causing "
            f"test is the FIRST failure in this worker's log — fix that "
            f"and this test will run again."
        )
    yield


# ── Custom-shard cascade guard ──────────────────────────────────────


def _is_custom_shard_test(item) -> bool:
    """Tests under ``tests/custom/`` each build their own multi-node shard.

    They share the cascade pattern: one shard-bringup failure on the xdist
    worker poisons subsequent shard creations on that worker (suspected
    environmental causes — leaked ports, TIME_WAIT sockets, fd pressure).
    The guard only fires for tests matching this directory.
    """
    return "tests/custom/" in str(item.fspath)


def _extract_error_line(longrepr: str) -> str:
    """Pull the "E   <Type>: <message>" line out of a pytest longrepr.

    Falls back to the first longrepr line if the standard format isn't
    present. Truncated to 200 chars to keep skip messages readable.
    """
    for line in longrepr.split("\n"):
        stripped = line.lstrip()
        if stripped.startswith("E   "):
            return stripped[4:].strip()[:200]
    return longrepr.split("\n")[0][:200]


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Detect shard bring-up failures and mark this xdist worker
    appropriately so subsequent dependent tests can fail-fast.

    Two cascade patterns covered:

    1. **Custom-shard worker degradation** — a test in ``tests/custom/``
       creates its own multi-node shard, and the bring-up fails (node
       exits before reaching Running). Subsequent custom-shard tests on
       the same worker tend to fail the same way (environmental
       degradation: leaked ports, TIME_WAIT sockets, fd pressure).
       Trigger: ``call`` phase failure on a ``tests/custom/`` test.

    2. **shared_shard initial-creation cascade** — the session-scoped
       ``shared_shard`` fixture fails during setup (typically: boot
       didn't reach Running). pytest caches the exception and re-raises
       it for every dependent test, producing 20+ ERRORs at setup that
       all trace to the same root cause. Trigger: ``setup`` phase
       failure on any test that declares ``shared_shard`` in its
       fixture closure.

    Once set, each flag persists for the rest of the xdist worker's
    lifetime — workers do not self-heal from either pattern.
    """
    outcome = yield
    report = outcome.get_result()
    if report.when == "call":
        # Record outcome so fixture-scoped shard teardown (which runs after the
        # report is cleared) can honor --keep-on-failure. Inline teardown reads
        # the in-flight exception directly; see infra/run_outcome.py.
        from .infra.run_outcome import note_call_outcome

        note_call_outcome(report.failed)
    if not report.failed:
        return
    longrepr = str(report.longrepr or "")
    is_shard_bringup_failure = (
        "exited before reaching Running" in longrepr
        or "did not reach Running" in longrepr
        or "docker compose up failed" in longrepr
    )
    if not is_shard_bringup_failure:
        return

    error_line = _extract_error_line(longrepr)

    # Custom-shard worker degradation (test body failure in tests/custom/)
    if report.when == "call" and _is_custom_shard_test(item):
        item.session._custom_shard_worker_degraded = True
        item.session._custom_shard_degradation_at = time.time()
        item.session._custom_shard_degradation_reason = error_line

    # shared_shard initial-creation cascade (setup-phase failure of a
    # shared_shard-dependent test = the fixture itself failed to come up)
    if report.when == "setup" and "shared_shard" in item.fixturenames:
        item.session._shared_shard_init_failed = True
        item.session._shared_shard_init_failure_at = time.time()
        item.session._shared_shard_init_failure_reason = error_line


def pytest_runtest_setup(item):
    """Pre-fixture-resolution guard: skip if shared_shard's initial
    creation failed earlier in this xdist worker's session.

    pytest caches a failed session-scoped fixture's exception and
    re-raises it for every dependent test's setup phase. Without this
    hook, each dependent test ERRORs with the same cached boot timeout
    (300s × dozens of tests = many minutes wasted). With it, only the
    first test errors (the actual cascade trigger); subsequent tests
    skip in ~1ms with a pointer to the root cause.

    Runs before any fixture resolution because it's a hook, not a
    function-scope autouse fixture — those run AFTER session-scope
    fixtures and would never get a chance when shared_shard's cached
    exception is re-raised at setup.
    """
    if "shared_shard" not in item.fixturenames:
        return
    session = item.session
    if not getattr(session, "_shared_shard_init_failed", False):
        return
    elapsed = time.time() - session._shared_shard_init_failure_at
    reason = session._shared_shard_init_failure_reason
    pytest.skip(
        f"Skipping shared_shard test: shared_shard fixture failed to "
        f"instantiate {elapsed:.0f}s ago in this xdist worker — {reason!r}. "
        f"All subsequent shared_shard tests will skip until investigated. "
        f"Check the FIRST shared_shard ERROR in this worker's log."
    )


@pytest.fixture(autouse=True)
def _custom_shard_cascade_guard(request):
    """Skip custom-shard tests after a prior shard-bring-up failure on
    this xdist worker.

    Works in tandem with the ``pytest_runtest_makereport`` hook: when a
    prior test in ``tests/custom/`` failed because a node didn't reach
    Running, the hook marks the worker degraded; this fixture sees the
    flag on subsequent custom-shard tests and skips them fast (~10ms)
    with a message pointing back to the original failure — instead of
    each test independently spending its full bring-up timeout (up to
    several minutes) failing the same way.
    """
    if not _is_custom_shard_test(request.node):
        yield
        return
    session = request.node.session
    if not getattr(session, "_custom_shard_worker_degraded", False):
        yield
        return
    elapsed = time.time() - session._custom_shard_degradation_at
    reason = session._custom_shard_degradation_reason
    pytest.skip(
        f"Skipping custom-shard test: a prior test in this xdist worker "
        f"failed to bring up its shard {elapsed:.0f}s ago — {reason!r}. "
        f"Worker environment is likely degraded (suspected leaked ports / "
        f"TIME_WAIT sockets / fd pressure). Fix the FIRST custom-shard "
        f"failure in this worker's log; subsequent tests will run again."
    )
    yield


# ── Log scanning ────────────────────────────────────────────────────


# Cross-test log-scan bookkeeping (per pytest process; each xdist worker
# owns its provider, so plain module globals are correct). Keyed by node
# name: the time of the last log record earlier per-test scans have
# already judged, and the allowance set of the last test that judged it.
# Consumed (and removed) by the retired-snapshot scan so a reused node
# name after a shard teardown starts fresh.
_judged_through: dict = {}
_last_scan_allowances: dict = {}


@pytest.fixture(autouse=True)
def check_node_logs_after_test(request, provider):
    """Post-test log scan for forbidden patterns on all active nodes.

    Runs after every test (shared, custom, standalone). Queries the
    provider for all active node handles and runs
    ``scan_lines_for_forbidden`` on each node's logs (via the
    provider-agnostic ``handle.logs()`` / ``iter_log_lines`` methods).

    Patterns are defined in ``infra/log_events.py`` as a single
    ``FORBIDDEN_PATTERNS`` dict — covers panics, KvStore failures,
    bonds-cache mismatches, missing DAG hashes, and other consensus or
    runtime bug signatures. Tests that legitimately exercise a known
    bug class can opt out per-pattern via
    ``@pytest.mark.allow_forbidden_patterns("KeyA", "KeyB", ...)``.

    Per-test (not per-session) so the failing test name surfaces, not
    whatever ran last, and the failure fires before teardown destroys
    the evidence.

    Provider-agnostic: works with Docker, Subprocess, K8s, or any
    future provider that implements the NodeHandle protocol.

    Per-test window: the node log is cumulative and ``shared_shard`` is
    session-scoped, so a forbidden pattern produced by one test — even a
    test that legitimately opts out via ``allow_forbidden_patterns`` —
    would otherwise re-trip every later test that inherits the same log.
    Only records logged after the test started are scanned. The window is
    keyed by record timestamps, not line counts: the node rotates its log
    file, and a line count taken while a rotation renamed the file left
    the window open over earlier tests' lines.
    """
    if not provider.node_logs_available:
        yield
        logging.warning(
            "Node logs are not readable through the %s; the forbidden-pattern "
            "scan for %s must run on the node hosts.",
            type(provider).__name__,
            request.node.nodeid,
        )
        return

    retired_before_test = {
        id(snapshot) for snapshot in getattr(provider, "retired_log_snapshots", [])
    }
    active_at_setup = {handle.name for handle in getattr(provider, "active_handles", [])}
    from .infra.log_events import (
        LogWindow,
        format_errors,
        judged_before,
        record_scanned,
        scan_lines_for_forbidden,
        scan_retired_snapshot,
    )

    window_opened = judged_before(datetime.now(timezone.utc))

    yield

    # Collect opt-out keys from this test's markers.
    allowed = frozenset()
    for marker in request.node.iter_markers("allow_forbidden_patterns"):
        allowed = allowed | frozenset(marker.args)

    forbidden: list = []
    scan_errors: list = []

    # Scan logs from retired nodes FIRST — transient nodes detached during
    # this test (e.g., observers attached via the ``add_observer`` context
    # manager) AND shards destroyed by module-fixture teardown, whose
    # snapshots surface here during the NEXT test's scan. Ownership and
    # windowing semantics live in ``scan_retired_snapshot``: the
    # already-judged prefix is skipped (re-judging it mis-attributed the
    # previous test's allowed ComputationOutOfPhlogistons lines to
    # test_bridge_api_exploratory), and the teardown-window tail is judged
    # under the owning test's allowances. For nodes active at this test's
    # setup and retired during its body, the new tail uses this test's
    # allowances while the earlier teardown gap retains its prior owner.
    #
    # Ordering is load-bearing: a NEW shard can reuse a retired node's
    # name (dedicated shard torn down, session shard created — container
    # names are identical). The retired entries must be popped before the
    # active-handle loop below writes fresh bookkeeping for the same
    # names, or the retired snapshot would be judged against the new
    # node's judged-through time.
    for snapshot in getattr(provider, "retired_log_snapshots", []):
        current_opened = None
        if id(snapshot) not in retired_before_test and snapshot.name in active_at_setup:
            current_opened = window_opened
        if getattr(snapshot, "read_error", None) is not None:
            scan_errors.append(f"{snapshot.name} (retired): {snapshot.read_error}")
        forbidden.extend(
            scan_retired_snapshot(
                snapshot.name,
                snapshot.log_text,
                _judged_through,
                _last_scan_allowances,
                allowed,
                current_opened=current_opened,
            )
        )
    if hasattr(provider, "clear_retired_log_snapshots"):
        provider.clear_retired_log_snapshots()

    for handle in provider.active_handles:
        try:
            # Stream the log file line-by-line when the provider supports it
            # (subprocess) so a large node log isn't loaded whole + splitlines
            # into memory during the post-test scan. Fall back to the string
            # API for providers without a streaming iterator.
            iter_lines = getattr(handle, "iter_log_lines", None)
            lines = iter_lines() if iter_lines is not None else handle.logs().splitlines()
            window = LogWindow(window_opened)
            forbidden.extend(scan_lines_for_forbidden(window.lines(lines), handle.name, allowed))
            record_scanned(
                handle.name, window.last_logged, _judged_through, _last_scan_allowances, allowed
            )
        except Exception as exc:
            # Fail closed: a failed scan records nothing. The judged-through
            # time must not advance (the window was not judged), and this
            # test's allowances must not be attached to lines it never
            # judged — accumulating allowances across failed scans could
            # hide a forbidden event produced under a stricter test.
            scan_errors.append(f"{handle.name}: {exc}")

    if forbidden:
        scan_errors.insert(0, format_errors(forbidden))
    if scan_errors:
        pytest.fail("Log scan failed:\n" + "\n".join(scan_errors), pytrace=False)


# ── Resource monitoring ──────────────────────────────────────────────


@pytest.fixture(scope="session", autouse=True)
def resource_monitor(request):
    """Watch node resource usage during the test session.

    Host protection is ALWAYS active and fails the run when breached. For the
    subprocess provider it runs in an out-of-process guardian that SIGKILLs the
    nodes on any of: total node RSS over ``--rss-ceiling-mb``, host available
    RAM under ``--host-free-floor-mb`` (swap-thrash), or 1-min load over
    ``--host-load-factor * cores`` (CPU freeze). Being a separate process, it
    survives a freeze that would starve the in-process monitor thread. The
    Docker provider keeps the in-process RSS ceiling.

    ``--monitor`` additionally writes the time-series CSV plus a per-node
    Prometheus ``/metrics`` scrape; without it, only the host-protection kill runs.

    In parallel mode, only the first worker (gw0) or the master process
    runs the monitor to avoid duplicate sampling. The monitor's global
    Docker discovery ensures it captures containers from all workers.
    """
    # In xdist parallel mode, only run monitor on gw0 (or master)
    worker_id = getattr(request.config, "workerinput", {}).get("workerid", "")
    if worker_id and worker_id != "gw0":
        yield None
        return

    from .infra.resource_monitor import ResourceMonitor

    # Provider-agnostic sampling: get the session's provider so the monitor can
    # enumerate node handles (works for subprocess + Docker) and write per-run
    # output files alongside the session's data. ``output_dir`` resolves to the
    # provider's session root when available.
    provider = request.getfixturevalue("provider")
    # CSV + /metrics output only when --monitor; the ceiling kill runs regardless.
    output_dir = provider.monitor_output_dir if request.config.getoption("--monitor") else None

    # The provider declares whether (and how) its nodes can be guarded
    # out-of-process: host-process providers (subprocess) return a pgrep token,
    # platform-capped providers (Docker/K8s) return None and use the in-process
    # ceiling. The monitor stays provider-neutral.
    guardian_token = getattr(provider, "host_process_guardian_token", lambda: None)()

    ceiling = request.config.getoption("--rss-ceiling-mb")
    if ceiling is None:
        # Host-aware default: the ceiling must scale with the host it
        # protects — a fixed number is simultaneously too small for a big
        # dedicated VM and too generous for a small laptop.
        from .infra.resource_monitor import _host_total_memory_mb

        total_mb = _host_total_memory_mb()
        ceiling = max(5000, int(total_mb // 2)) if total_mb else 5000
        logging.info("rss-ceiling derived from host RAM: %d MB", ceiling)
    free_floor = request.config.getoption("--host-free-floor-mb")
    load_factor = request.config.getoption("--host-load-factor")
    monitor = ResourceMonitor(
        interval=3.0,
        provider=provider,
        output_dir=output_dir,
        rss_ceiling_mb=(ceiling if ceiling and ceiling > 0 else None),
        guardian_token=guardian_token,
        host_free_floor_mb=(free_floor if free_floor and free_floor > 0 else None),
        host_load_factor=(load_factor if load_factor and load_factor > 0 else None),
    )
    monitor.start()
    yield monitor
    monitor.stop()
    logging.info(monitor.report())
    if monitor.breach is not None:
        pytest.fail(monitor.breach, pytrace=False)


def pytest_terminal_summary(terminalreporter):
    summary = activation_warning_summary()
    if summary:
        terminalreporter.write_line(summary)
