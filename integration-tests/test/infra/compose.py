"""Docker Compose file generator for custom shards.

Generates a compose YAML with a bootstrap node + N validators, using
per-shard-scoped container names, volume names, and network names so
neither parallel sessions nor sequential shards within one session can
collide.

Resource naming (``scope`` = ``{session_id}-s{shard_ordinal}``):
  - Container names: ``rnode.test.{scope}.{role}``
  - Network: ``f1r3fly-test-{scope}``
  - Volumes: short ``{role}-data`` names, and ``{role}-signing`` for nodes
    with a validator key, project-prefixed by compose
  - Rust-only (no Scala/JVM support)
  - All resources registered with ``DockerCleanupRegistry``
"""

from __future__ import annotations

import logging
import os
import tempfile
from typing import Dict, List

import yaml

from .cleanup import DockerCleanupRegistry
from .config import ResourcePaths, ShardConfig
from .keys import BOOTSTRAP_NODE_ID
from .types import PortMapping, deploy_queue_key

logger = logging.getLogger(__name__)

# The bootstrap private key is always the same (matches certs/bootstrap/)
_BOOTSTRAP_PRIVATE_KEY_HEX = "5f668a7ee96d944a4494cc947e4005e172d7ab3461ee5538f1f2a45a835e9657"

# rnode hardcodes 40400-40405 for its listen sockets. The Linux default
# ephemeral range (32768-60999) overlaps, so an outbound TCP from rnode at
# startup can be assigned one of those ports as its source — blocking
# rnode's subsequent server bind with EADDRINUSE at
# servers_instances.rs:155. Reserve the range inside each container's
# network namespace via sysctl so the kernel never picks them as ephemeral.
_NODE_PORT_RESERVATION_SYSCTLS: List[str] = [
    "net.ipv4.ip_local_reserved_ports=40400-40405",
]

# Harness nodes log to the rotating file sink only. conf/rust.conf selects
# stdout for Compose deployments, but the log scans (DockerNodeHandle.logs /
# archive_log) need the full rotated history, not the daemon's capped
# json-file tail — and `both` would double disk use (f1r3node-rust
# TASK-020-3). A root flag: the node CLI rejects it after the `run`
# subcommand. Startup errors and panics still reach stderr, which keeps the
# `docker logs` fallback useful when the node dies before the sink opens.
NODE_LOG_SINK_ARGS: List[str] = ["--log-sink=file"]

DEPLOY_QUEUE_ENTRYPOINT = "/opt/docker/bin/deploy-queue"

# A node with a validator key keeps a record of the last block it signed, on a
# volume of its own so that removing the data volume leaves it.
# conf/rust.conf and conf/standalone-dev.conf read the path from
# SIGNING_RECORD_PATH.
SIGNING_RECORD_DIR = "/var/lib/rnode-signing"
SIGNING_RECORD_PATH = f"{SIGNING_RECORD_DIR}/record"


def generate_compose(
    config: ShardConfig,
    genesis_dir: str,
    port_assignments: Dict[str, PortMapping],
    scope: str,
    paths: ResourcePaths,
    registry: DockerCleanupRegistry,
) -> str:
    """Generate a docker-compose YAML for a custom shard.

    ``scope`` is the per-shard naming scope (``{session_id}-s{n}``): every
    container name and the network carry it, so sequential shards in one
    session share nothing — no reused DNS names, no shared network for a
    leaked container to relay foreign blocks over.

    ``port_assignments`` maps role names (``"boot"``, ``"validator1"``, etc.)
    to their host port mappings. The caller (DockerProvider) handles port
    allocation via ``PortAllocator``.

    Returns the path to the generated compose YAML file.
    """
    network_name = f"f1r3fly-test-{scope}"

    def container_name(role: str) -> str:
        return f"rnode.test.{scope}.{role}"

    def volume_name(role: str) -> str:
        # Short name — Docker Compose prepends the project name (test-{scope})
        return f"{role}-data"

    def signing_volume_name(role: str) -> str:
        return f"{role}-signing"

    bootstrap_host = container_name("boot")
    bootstrap_url = f"rnode://{BOOTSTRAP_NODE_ID}@{bootstrap_host}?protocol=40400&discovery=40404"

    def _extra_cli(node_key: str) -> List[str]:
        merged = dict(config.global_cli_options)
        merged.update(config.per_node_cli_options.get(node_key, {}))
        flags: List[str] = []
        for k, v in sorted(merged.items()):
            flags.append(k if v == "" else f"{k}={v}")
        return flags

    services: Dict = {}

    # ── Bootstrap node ──
    boot_ports = port_assignments["boot"]
    boot_command = [
        *NODE_LOG_SINK_ARGS,
        "run",
        f"--host={bootstrap_host}",
        f"--bootstrap={bootstrap_url}",
        "--allow-private-addresses",
        f"--validator-private-key={_BOOTSTRAP_PRIVATE_KEY_HEX}",
        f"--required-signatures={config.effective_required_signatures}",
        "--ceremony-master-mode",
    ]
    if config.ftt is not None:
        boot_command.append(f"--fault-tolerance-threshold={config.ftt}")
    if not config.heartbeat:
        boot_command.append("--heartbeat-disabled")
    boot_command += _extra_cli("boot")

    services["boot"] = {
        "image": config.effective_image,
        "pull_policy": "never",
        "user": "root",
        "restart": "no",
        "container_name": bootstrap_host,
        "networks": [network_name],
        "sysctls": list(_NODE_PORT_RESERVATION_SYSCTLS),
        "command": boot_command,
        "ports": [
            f"{boot_ports.protocol}:40400",
            f"{boot_ports.grpc_ext}:40401",
            f"{boot_ports.grpc_int}:40402",
            f"{boot_ports.http}:40403",
            f"{boot_ports.discovery}:40404",
            f"{boot_ports.admin}:40405",
        ],
        "volumes": [
            f"{volume_name('boot')}:/var/lib/rnode",
            f"{signing_volume_name('boot')}:{SIGNING_RECORD_DIR}",
            f"{paths.rust_conf}:/var/lib/rnode/rnode.conf",
            f"{genesis_dir}/wallets.txt:/var/lib/rnode/genesis/wallets.txt",
            f"{genesis_dir}/bonds.txt:/var/lib/rnode/genesis/bonds.txt",
            f"{paths.certs_dir}/bootstrap/node.certificate.pem:/var/lib/rnode/node.certificate.pem:ro",
            f"{paths.certs_dir}/bootstrap/node.key.pem:/var/lib/rnode/node.key.pem:ro",
        ],
        "environment": [
            "OPENAI_ENABLED=false",
            f"SIGNING_RECORD_PATH={SIGNING_RECORD_PATH}",
            # RUST_LOG only passes through when the caller set it; RUST_LOG fully
            # overrides the node's logging.filter (conf/rust.conf), which
            # otherwise drives log levels — same contract as the subprocess
            # provider.
            *([f"RUST_LOG={os.environ['RUST_LOG']}"] if "RUST_LOG" in os.environ else []),
        ],
    }
    registry.register_container(bootstrap_host)
    registry.register_volume(volume_name("boot"))
    registry.register_volume(signing_volume_name("boot"))

    # ── Validator nodes ──
    for idx, (identity, _stake) in enumerate(config.bonds):
        slot = idx + 1
        node_key = f"validator{slot}"
        host = container_name(node_key)
        cert_dir = f"validator{slot}"
        v_ports = port_assignments[node_key]

        validator_command = [
            *NODE_LOG_SINK_ARGS,
            "run",
            f"--host={host}",
            "--allow-private-addresses",
            f"--bootstrap={bootstrap_url}",
            f"--validator-public-key={identity.public_hex}",
            f"--validator-private-key={identity.private_hex}",
            "--genesis-validator",
            f"--required-signatures={config.effective_required_signatures}",
        ]
        if config.ftt is not None:
            validator_command.append(f"--fault-tolerance-threshold={config.ftt}")
        if not config.heartbeat:
            validator_command.append("--heartbeat-disabled")
        validator_command += _extra_cli(node_key)

        client_ports = [f"{v_ports.grpc_ext}:40401", f"{v_ports.http}:40403"]
        if config.deploy_queue:
            queue_key = deploy_queue_key(slot)
            queue_host = container_name(queue_key)
            services[queue_key] = {
                "image": config.effective_image,
                "pull_policy": "never",
                "user": "root",
                "restart": "no",
                "container_name": queue_host,
                "depends_on": [node_key],
                "networks": [network_name],
                "entrypoint": [DEPLOY_QUEUE_ENTRYPOINT],
                "command": [
                    f"--node-grpc=http://{host}:40401",
                    f"--node-http=http://{host}:40403",
                    "--data-dir=/var/lib/deploy-queue",
                ],
                "ports": client_ports,
                "volumes": [f"{volume_name(queue_key)}:/var/lib/deploy-queue"],
                "environment": [
                    *([f"RUST_LOG={os.environ['RUST_LOG']}"] if "RUST_LOG" in os.environ else []),
                ],
            }
            registry.register_container(queue_host)
            registry.register_volume(volume_name(queue_key))
            client_ports = []

        services[node_key] = {
            "image": config.effective_image,
            "pull_policy": "never",
            "user": "root",
            "restart": "no",
            "container_name": host,
            "depends_on": ["boot"],
            "networks": [network_name],
            "sysctls": list(_NODE_PORT_RESERVATION_SYSCTLS),
            "command": validator_command,
            "ports": [
                f"{v_ports.protocol}:40400",
                f"{v_ports.grpc_int}:40402",
                f"{v_ports.discovery}:40404",
                f"{v_ports.admin}:40405",
                *client_ports,
            ],
            "volumes": [
                f"{volume_name(node_key)}:/var/lib/rnode",
                f"{signing_volume_name(node_key)}:{SIGNING_RECORD_DIR}",
                f"{paths.rust_conf}:/var/lib/rnode/rnode.conf",
                f"{genesis_dir}/wallets.txt:/var/lib/rnode/genesis/wallets.txt",
                f"{genesis_dir}/bonds.txt:/var/lib/rnode/genesis/bonds.txt",
                f"{paths.certs_dir}/{cert_dir}/node.certificate.pem:/var/lib/rnode/node.certificate.pem:ro",
                f"{paths.certs_dir}/{cert_dir}/node.key.pem:/var/lib/rnode/node.key.pem:ro",
            ],
            "environment": [
                "OPENAI_ENABLED=false",
                f"SIGNING_RECORD_PATH={SIGNING_RECORD_PATH}",
                # RUST_LOG only passes through when the caller set it; RUST_LOG fully
                # overrides the node's logging.filter (conf/rust.conf), which
                # otherwise drives log levels — same contract as the subprocess
                # provider.
                *([f"RUST_LOG={os.environ['RUST_LOG']}"] if "RUST_LOG" in os.environ else []),
            ],
        }
        registry.register_container(host)
        registry.register_volume(volume_name(node_key))
        registry.register_volume(signing_volume_name(node_key))

    # ── Readonly observer (optional) ──
    if config.include_readonly:
        ro_key = "readonly"
        ro_host = container_name(ro_key)
        ro_ports = port_assignments[ro_key]

        ro_command = [
            *NODE_LOG_SINK_ARGS,
            "run",
            f"--host={ro_host}",
            f"--bootstrap={bootstrap_url}",
            "--no-upnp",
            "--allow-private-addresses",
            "--heartbeat-disabled",  # readonly never proposes regardless of shard config
        ]
        # The observer checks genesis against the inputs genesis is built
        # from, the threshold among them.
        if config.ftt is not None:
            ro_command.append(f"--fault-tolerance-threshold={config.ftt}")
        ro_command += _extra_cli(ro_key)

        services[ro_key] = {
            "image": config.effective_image,
            "pull_policy": "never",
            "user": "root",
            "restart": "no",
            "container_name": ro_host,
            "depends_on": ["boot"],
            "networks": [network_name],
            "sysctls": list(_NODE_PORT_RESERVATION_SYSCTLS),
            "command": ro_command,
            "ports": [
                f"{ro_ports.protocol}:40400",
                f"{ro_ports.grpc_ext}:40401",
                f"{ro_ports.grpc_int}:40402",
                f"{ro_ports.http}:40403",
                f"{ro_ports.discovery}:40404",
                f"{ro_ports.admin}:40405",
            ],
            "volumes": [
                f"{volume_name(ro_key)}:/var/lib/rnode",
                f"{paths.rust_conf}:/var/lib/rnode/rnode.conf",
                f"{genesis_dir}/wallets.txt:/var/lib/rnode/genesis/wallets.txt",
                f"{genesis_dir}/bonds.txt:/var/lib/rnode/genesis/bonds.txt",
            ],
            "environment": [
                "OPENAI_ENABLED=false",
                # RUST_LOG only passes through when the caller set it; RUST_LOG fully
                # overrides the node's logging.filter (conf/rust.conf), which
                # otherwise drives log levels — same contract as the subprocess
                # provider.
                *([f"RUST_LOG={os.environ['RUST_LOG']}"] if "RUST_LOG" in os.environ else []),
            ],
        }
        registry.register_container(ro_host)
        registry.register_volume(volume_name(ro_key))

    for node_key, cpus in config.per_node_cpus.items():
        services[node_key]["cpuset"] = ",".join(map(str, sorted(cpus)))

    # ── Compose structure ──
    all_volumes = [volume_name("boot"), signing_volume_name("boot")]
    for i in range(len(config.bonds)):
        all_volumes += [
            volume_name(f"validator{i + 1}"),
            signing_volume_name(f"validator{i + 1}"),
        ]
    if config.deploy_queue:
        all_volumes += [volume_name(deploy_queue_key(i + 1)) for i in range(len(config.bonds))]
    if config.include_readonly:
        all_volumes.append(volume_name("readonly"))

    compose = {
        "services": services,
        "volumes": {name: None for name in all_volumes},
        "networks": {
            network_name: {
                "name": network_name,
                "driver": "bridge",
            }
        },
    }

    fd, compose_path = tempfile.mkstemp(prefix=f"test-{scope}-shard-", suffix=".yml")
    with os.fdopen(fd, "w") as f:
        yaml.dump(compose, f, default_flow_style=False, sort_keys=False)

    registry.register_tempfile(compose_path)
    registry.register_network(network_name)

    logger.info("Generated compose: %s (%d services)", compose_path, len(services))
    return compose_path
