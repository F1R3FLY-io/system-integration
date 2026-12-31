"""Configuration dataclasses for the test framework.

Pure data — describes what to create, not how to create it.
The Provider implementations interpret these to build infrastructure.
"""

from __future__ import annotations

import dataclasses
import os
from typing import Dict, FrozenSet, List, Optional, Tuple

from .protocol import configured_protocol_version, protocol_conf_copies, session_conf_text
from .types import NodeRole, ValidatorIdentity

_DEFAULT_IMAGE = "f1r3flyindustries/f1r3fly-rust:latest"


# Cached conf values — parsed once on first access
def resolve_node_image() -> str:
    """Resolve the node Docker image from the ``F1R3FLY_NODE_IMAGE`` env var.

    Falls back to the default Rust node image if unset.
    """
    return os.environ.get("F1R3FLY_NODE_IMAGE") or _DEFAULT_IMAGE


def resolve_node_binary(repo_root: str) -> str:
    """Resolve the node binary path from the ``F1R3FLY_NODE_BINARY`` env var.

    Falls back to ``services/f1r3node-rust/target/release/node`` under the
    repo root. Used by ``SubprocessProvider`` to spawn nodes directly
    without Docker. The binary must be pre-built — set ``F1R3FLY_NODE_BINARY``
    or run ``cd services/f1r3node-rust && cargo build --release -p node``.
    """
    override = os.environ.get("F1R3FLY_NODE_BINARY")
    if override:
        return override
    return os.path.join(repo_root, "services", "f1r3node-rust", "target", "release", "node")


def resolve_deploy_queue_binary(repo_root: str) -> str:
    """Resolve the deploy queue binary from ``F1R3FLY_DEPLOY_QUEUE_BINARY``.

    Falls back to ``services/f1r3node-rust/target/release/deploy-queue``. Only
    a subprocess shard with ``deploy_queue`` set needs it.
    """
    override = os.environ.get("F1R3FLY_DEPLOY_QUEUE_BINARY")
    if override:
        return override
    return os.path.join(repo_root, "services", "f1r3node-rust", "target", "release", "deploy-queue")


def resolve_node_defaults_conf(repo_root: str) -> str:
    """Resolve the node's defaults.conf path.

    Resolution order:
    1. ``F1R3FLY_NODE_DEFAULTS_CONF`` env var (explicit path; CI sets this).
    2. ``<repo_root>/services/f1r3node-rust/node/src/main/resources/defaults.conf``
       — standard local-dev layout where f1r3node-rust is cloned under
       system-integration's ``services/``.
    3. ``<parent of repo_root>/node/src/main/resources/defaults.conf``
       — CI layout where f1r3node is the outer checkout and
       system-integration is nested inside it.

    Raises FileNotFoundError listing all candidates tried if none match.
    """
    override = os.environ.get("F1R3FLY_NODE_DEFAULTS_CONF")
    if override:
        if not os.path.isfile(override):
            raise FileNotFoundError(
                f"F1R3FLY_NODE_DEFAULTS_CONF={override} but file does not exist"
            )
        return override

    candidates = [
        os.path.join(
            repo_root,
            "services",
            "f1r3node-rust",
            "node",
            "src",
            "main",
            "resources",
            "defaults.conf",
        ),
        os.path.join(
            os.path.dirname(repo_root),
            "node",
            "src",
            "main",
            "resources",
            "defaults.conf",
        ),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path

    raise FileNotFoundError(
        "Could not locate node defaults.conf. Tried:\n"
        + "\n".join(f"  - {p}" for p in candidates)
        + "\n\nSet F1R3FLY_NODE_DEFAULTS_CONF to point at the node's "
        "defaults.conf, or clone f1r3node-rust into services/."
    )


@dataclasses.dataclass(frozen=True)
class TimeoutConfig:
    """Base timeout values. Everything else derives from these via scale."""

    # 300s (was 90s) — accommodates the LFS forward-horizon rspace
    # history sync that runs during joiner Initializing→Running
    # transition (services/f1r3node-rust/casper/src/rust/engine/
    # lfs_horizon_requester.rs). With max-parent-depth=100 default,
    # a joiner against a non-trivial DAG syncs N ancestor rspace
    # roots from peers; each root is a full StoreItemsMessage
    # exchange (often paginated). Observed depths up to 130 roots
    # under bonding-test bg load (~1+s per root). 300s covers that
    # plus headroom; tests against shallow/empty DAGs unaffected
    # since the sync just completes faster.
    node_startup: int = 300
    # 30s (was 10s) — this gates on *block production*, not network latency:
    # the deploy has to land in a proposed block, so the floor is heartbeat
    # cadence. At 10s it was 3x smaller than the next smallest timeout here and
    # on the same order as a single gRPC probe under `-n 16` load, which let
    # poll_until degenerate to one attempt (see infra/polling.py). 30s puts it
    # in line with port_release/finalization/command.
    deploy_inclusion: int = 30
    # A deploy's Finalized verdict waits for the LFB's floor to cover its block,
    # about one finality round after the block itself finalizes.
    finalization: int = 105
    command: int = 60
    port_release: int = 30
    # Budget for an epoch boundary to move pending withdrawers out of the active
    # set: a few short epochs of blocks by construction (not contention), so it
    # needs more than a single finalization.
    epoch_transition: int = 90
    # Budget per block for waits counted in blocks, such as a quarantine
    # elapsing. About twice the ~5 s a block takes on a lightly loaded
    # short-epoch shard.
    block_interval: float = 10.0
    poll_interval: float = 2.0
    scale: float = 1.0


# conf/rust.conf's max-parent-depth and the node's default deploy-lifespan.
MAX_PARENT_DEPTH = 25
DEPLOY_LIFESPAN = 300


def minimum_quarantine(epoch_length: int, deploy_lifespan: int = DEPLOY_LIFESPAN) -> int:
    """The shortest quarantine genesis accepts for ``epoch_length``: two epochs
    of ejection grace, plus the retention window (max-parent-depth plus the
    longest of the deploy lifespan, the claim deadline and the epoch, the claim
    deadline being one epoch), plus an epoch."""
    return 3 * epoch_length + MAX_PARENT_DEPTH + max(deploy_lifespan, epoch_length)


# A short epoch for suites that wait on epoch boundaries (bond activation,
# withdrawal moves), with the shortest quarantine the node accepts for it.
SHORT_EPOCH_LENGTH = 4
SHORT_EPOCH_QUARANTINE_LENGTH = minimum_quarantine(SHORT_EPOCH_LENGTH)
SHORT_EPOCH_CLI_OPTIONS: Dict[str, str] = {
    "--epoch-length": str(SHORT_EPOCH_LENGTH),
    "--quarantine-length": str(SHORT_EPOCH_QUARANTINE_LENGTH),
}

# A leaky-bucket profile for suites that wait on ejection. A silent validator
# drains below the threshold in 20 blocks and becomes ejectable 30 blocks
# later. The drain and the reward rate are the shipped values (140 and 630
# ppm) scaled by the same factor, so a validator holds or drains as it would
# under the shipped genesis, in fewer blocks. The observation window is not
# scaled with them: a validator resumed after a stall needs about 10 s to
# reconnect and acknowledge new blocks, about 11 blocks on a test shard, and
# the window must cover that recovery with margin. An ejection claim must
# resolve within an epoch, and grace lasts two; the epoch is long enough that
# a validator ejected just before another's leave takes effect still has the
# time a rejoin needs once the leave is finalized. The deploy lifespan is
# shortened with the rest of the profile, still above max-parent-depth, and
# the quarantine is the shortest the node accepts for this epoch and lifespan.
LIVENESS_PROFILE_EPOCH_LENGTH = 40
LIVENESS_PROFILE_DEPLOY_LIFESPAN = 50
LIVENESS_PROFILE_CLI_OPTIONS: Dict[str, str] = {
    "--epoch-length": str(LIVENESS_PROFILE_EPOCH_LENGTH),
    "--deploy-lifespan": str(LIVENESS_PROFILE_DEPLOY_LIFESPAN),
    "--quarantine-length": str(
        minimum_quarantine(LIVENESS_PROFILE_EPOCH_LENGTH, LIVENESS_PROFILE_DEPLOY_LIFESPAN)
    ),
    "--leaky-bucket-lambda-base-ppm": "5000",
    "--leaky-bucket-theta-eject-ppm": "900000",
    "--leaky-bucket-eject-observation-blocks": "30",
    "--leaky-bucket-reward-rate-ppm": "22500",
}


@dataclasses.dataclass(frozen=True)
class NodeConfig:
    """Configuration for a single node within a shard or standalone."""

    role: NodeRole
    identity: Optional[ValidatorIdentity] = None
    cli_flags: FrozenSet[str] = frozenset()
    cli_options: Dict[str, str] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class ShardConfig:
    """Complete shard configuration.

    Describes the desired shard topology and consensus parameters.
    The Provider creates nodes matching this configuration.

    FTT defaults to None, meaning the node uses its conf file value
    (conf/rust.conf is mounted into containers). Only set FTT when
    a test needs a specific override (e.g. ftt=-1 for instant finalization).
    """

    bonds: List[Tuple[ValidatorIdentity, int]]
    ftt: Optional[float] = None
    required_signatures: Optional[int] = None
    heartbeat: bool = True
    include_readonly: bool = False
    global_cli_options: Dict[str, str] = dataclasses.field(default_factory=dict)
    per_node_cli_options: Dict[str, Dict[str, str]] = dataclasses.field(default_factory=dict)
    # Host CPUs a node runs on from its first instruction, by node key ("boot",
    # "validator1", ..., "readonly"). A node absent here may use every CPU.
    per_node_cpus: Dict[str, FrozenSet[int]] = dataclasses.field(default_factory=dict)
    extra_wallets: Optional[List[Tuple[str, int]]] = None
    image: Optional[str] = None
    # A deploy queue in front of each validator. The queue serves the
    # validator's client ports (gRPC external and HTTP), so tests reach the
    # validator through it; the validator keeps its other ports.
    deploy_queue: bool = False

    def __post_init__(self) -> None:
        unknown = set(self.per_node_cpus) - set(self.node_keys)
        if unknown:
            raise ValueError(
                f"per_node_cpus names nodes this shard does not have: {sorted(unknown)}"
            )
        for node_key, cpus in self.per_node_cpus.items():
            if not cpus or any(cpu < 0 for cpu in cpus):
                raise ValueError(
                    f"per_node_cpus[{node_key!r}] must be a non-empty set of CPU "
                    f"numbers, got {sorted(cpus)}"
                )

    @property
    def node_keys(self) -> List[str]:
        keys = ["boot"] + [f"validator{i + 1}" for i in range(len(self.bonds))]
        if self.include_readonly:
            keys.append("readonly")
        return keys

    @property
    def effective_image(self) -> str:
        return self.image or resolve_node_image()

    @property
    def effective_required_signatures(self) -> int:
        if self.required_signatures is not None:
            return self.required_signatures
        return max(0, len(self.bonds) - 1)

    @property
    def validator_count(self) -> int:
        return len(self.bonds)


def deterministic_history_shard_config(**overrides) -> "ShardConfig":
    """A shard whose block history is entirely test-driven.

    One validator holds effectively all the stake and ``ftt=-1`` finalizes on its
    vote alone, so every propose finalizes immediately and without waiting on
    peers. ``heartbeat=False`` means nothing is proposed unless a test asks, so
    block heights are a function of the test rather than of elapsed time.

    Use for building a known-depth history — observer catch-up, LFS sync,
    missing-block retry. Do NOT use where the point is multi-validator agreement:
    the stake split makes the other two validators unable to affect finalization.

    ``overrides`` are applied on top, e.g. ``include_readonly=True``.
    """
    from .keys import VALIDATOR1_ID, VALIDATOR2_ID, VALIDATOR3_ID

    params = dict(
        bonds=[(VALIDATOR1_ID, 10_000_000), (VALIDATOR2_ID, 1), (VALIDATOR3_ID, 1)],
        ftt=-1,
        heartbeat=False,
    )
    params.update(overrides)
    return ShardConfig(**params)


@dataclasses.dataclass(frozen=True)
class ResourcePaths:
    """Absolute paths to config, genesis, and cert files.

    Resolved once at framework init. Fails fast if any file is missing.
    """

    rust_conf: str
    standalone_conf: str
    genesis_bonds: str
    genesis_wallets: str
    standalone_bonds: str
    standalone_wallets: str
    certs_dir: str
    repo_root: str
    integration_tests: str
    # Casper protocol version the session's nodes run, set at genesis by
    # ``rust_conf`` and ``standalone_conf``.
    protocol_version: int = 1

    @classmethod
    def resolve(cls, protocol_version: Optional[int] = None) -> "ResourcePaths":
        """The paths a session's nodes run from (``locate``), with node
        configs for ``protocol_version``.

        ``protocol_version`` selects the Casper protocol the session's nodes
        run. ``None``, or the version the base configs set, uses the base
        configs. Another version uses per-session copies of them with only
        ``protocol-version`` changed (``infra/protocol.py``)."""
        return cls.locate().with_protocol_version(protocol_version)

    @classmethod
    def locate(cls) -> "ResourcePaths":
        """Build paths relative to the integration-tests directory, and check
        that each one exists. The node configs are not read, so cleanup that
        needs only the directories does not depend on their protocol
        settings."""
        # integration-tests/test/infra/config.py → integration-tests/
        integration_tests = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        repo_root = os.path.dirname(integration_tests)

        paths = cls(
            rust_conf=os.path.join(repo_root, "conf", "rust.conf"),
            standalone_conf=os.path.join(repo_root, "conf", "standalone-dev.conf"),
            genesis_bonds=os.path.join(integration_tests, "genesis", "bonds.txt"),
            genesis_wallets=os.path.join(integration_tests, "genesis", "wallets.txt"),
            standalone_bonds=os.path.join(integration_tests, "genesis", "standalone-bonds.txt"),
            standalone_wallets=os.path.join(integration_tests, "genesis", "standalone-wallets.txt"),
            certs_dir=os.path.join(integration_tests, "certs"),
            repo_root=repo_root,
            integration_tests=integration_tests,
        )

        # Fail fast if any resource is missing
        for field in dataclasses.fields(paths):
            if field.name == "protocol_version":
                continue
            path = getattr(paths, field.name)
            if field.name in ("certs_dir", "repo_root", "integration_tests"):
                if not os.path.isdir(path):
                    raise FileNotFoundError(
                        f"Test resource directory '{field.name}' not found at {path}"
                    )
            elif not os.path.isfile(path):
                raise FileNotFoundError(f"Test resource file '{field.name}' not found at {path}")

        return paths

    def with_protocol_version(self, protocol_version: Optional[int]) -> "ResourcePaths":
        """These paths with node configs for ``protocol_version``."""
        texts = {}
        base = {}
        for conf in (self.rust_conf, self.standalone_conf):
            with open(conf, encoding="utf-8") as source:
                texts[conf] = source.read()
            base[conf] = configured_protocol_version(texts[conf], conf)
        if len(set(base.values())) != 1:
            raise ValueError(f"The base node configs set different protocol versions: {base}")
        (base_version,) = set(base.values())
        if protocol_version is None:
            protocol_version = base_version
        if all(
            session_conf_text(text, protocol_version, conf) == text for conf, text in texts.items()
        ):
            return dataclasses.replace(self, protocol_version=protocol_version)
        rust_conf, standalone_conf = protocol_conf_copies(
            [self.rust_conf, self.standalone_conf], protocol_version
        )
        return dataclasses.replace(
            self,
            rust_conf=rust_conf,
            standalone_conf=standalone_conf,
            protocol_version=protocol_version,
        )


@dataclasses.dataclass(frozen=True)
class NodeConf:
    """Effective node configuration parsed from defaults.conf + rust.conf.

    Merges the node's built-in defaults with our overrides to derive
    the values the node will actually use at runtime. Tests use this
    instead of hardcoding expected values.
    """

    shard_id: str
    ftt: float
    min_phlo_price: int
    native_token_name: str
    native_token_symbol: str
    native_token_decimals: int

    @classmethod
    def from_conf_files(cls, defaults_conf: str, override_conf: str) -> "NodeConf":
        """Parse and merge HOCON config files.

        Args:
            defaults_conf: Path to the node's built-in defaults.conf.
            override_conf: Path to our conf/rust.conf overrides.
        """
        from pyhocon import ConfigFactory

        base = ConfigFactory.parse_file(defaults_conf, resolve=False)
        overrides = ConfigFactory.parse_file(override_conf, resolve=False)

        def _get(key, default=None):
            """Get a value from overrides, falling back to base."""
            try:
                return overrides[key]
            except Exception:
                pass
            try:
                return base[key]
            except Exception:
                if default is not None:
                    return default
                raise

        shard_name = str(_get("casper.shard-name"))

        return cls(
            shard_id=shard_name,
            ftt=float(_get("casper.fault-tolerance-threshold")),
            min_phlo_price=int(_get("casper.min-phlo-price")),
            native_token_name=str(_get("casper.genesis-block-data.native-token-name")),
            native_token_symbol=str(_get("casper.genesis-block-data.native-token-symbol")),
            native_token_decimals=int(_get("casper.genesis-block-data.native-token-decimals")),
        )

    @classmethod
    def resolve(cls) -> "NodeConf":
        """Resolve from standard paths relative to the repo root.

        ``defaults.conf`` is located via :func:`resolve_node_defaults_conf`,
        which supports an env-var override plus local-dev and CI fallback
        layouts. ``rust.conf`` is always at ``<repo_root>/conf/rust.conf``.
        """
        integration_tests = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        repo_root = os.path.dirname(integration_tests)

        defaults_conf = resolve_node_defaults_conf(repo_root)
        override_conf = os.path.join(repo_root, "conf", "rust.conf")

        return cls.from_conf_files(defaults_conf, override_conf)
