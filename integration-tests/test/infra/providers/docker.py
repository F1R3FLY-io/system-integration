"""Docker provider — creates nodes via docker compose / docker run.

Implements the ``Provider`` protocol for Docker-based test environments.
Shard containers, volumes, and networks are scoped per shard
(``{session_id}-s{n}``) so neither parallel sessions nor sequential
shards within one session can collide; standalone nodes carry their own
per-instance scope.
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from ..cleanup import DockerCleanupRegistry, session_patterns
from ..compose import (
    NODE_LOG_SINK_ARGS,
    SIGNING_RECORD_DIR,
    SIGNING_RECORD_PATH,
    generate_compose,
)
from ..config import NodeConfig, ResourcePaths, ShardConfig, resolve_node_image
from ..first_use import confirm_fresh_validators, first_use_enabled, register_fresh_shard
from ..genesis import generate_genesis
from ..keys import BOOTSTRAP_NODE_ID
from ..ports import PortAllocator
from ..run_outcome import current_test_failed
from ..timeouts import TimeoutHierarchy
from ..types import (
    DEPLOY_QUEUE_PREFIX,
    NodeRole,
    PortMapping,
    ValidatorIdentity,
    deploy_queue_key,
)
from .base import (
    RetiredLogSnapshot,
    archive_handles,
    archive_root_for,
    genesis_pin_env,
    wait_for_deploy_queues,
    wait_for_handles_or_archive,
)

logger = logging.getLogger(__name__)

# Bootstrap private key — same across all shards (matches shipped certs)
_BOOTSTRAP_PRIVATE_KEY = "5f668a7ee96d944a4494cc947e4005e172d7ab3461ee5538f1f2a45a835e9657"

_NODE_DATA_DIR = "/var/lib/rnode"

# rnode hardcodes 40400-40405 for its listen sockets (transport / ext gRPC /
# int gRPC / HTTP / discovery / admin). The Linux default ephemeral range
# (32768-60999) overlaps with these — an outbound TCP from rnode at startup
# (e.g. ApprovedBlockRequest to bootstrap) can be assigned 40400 as its
# source port, which then blocks rnode's subsequent server bind with
# EADDRINUSE at servers_instances.rs:155. Each container has its own
# network namespace, so the host-level sysctl on the OCI runner doesn't
# propagate — reserve the range per-container via --sysctl.
_NODE_PORT_RESERVATION_ARGS: List[str] = [
    "--sysctl",
    "net.ipv4.ip_local_reserved_ports=40400-40405",
]

# The daemon's json-file driver is unbounded by default, so a debug-level run
# (gigabytes per minute across a shard) fills the host disk and takes the run
# with it. Cap the stdout copy: the node's own rotating file sink is the
# authoritative log that scans read, and this buffer only has to cover the
# startup-crash case where the file sink never opened.
_NODE_LOG_OPTS: List[str] = [
    "--log-opt",
    "max-size=100m",
    "--log-opt",
    "max-file=3",
]


# Probe for per-core CPU accounting, run inside the container. cgroup v1
# exposes cumulative per-core nanoseconds directly (cpuacct.usage_percpu);
# cgroup v2 dropped per-CPU accounting entirely, so the fallback dumps every
# thread's /proc stat line — cumulative utime/stime, the core the thread last
# ran on, and its start time — and the caller attributes CPU-time deltas to
# cores. A thread that migrated cores mid-interval is attributed wholly to
# its current core, so the v2 path is an approximation (a cell can briefly
# exceed 100% of one core); peaks per core remain representative at the
# monitor's multi-second sampling interval.
#
# The v1 file must be the CONTAINER's cgroup, not the mount root: with a host
# cgroup namespace (the classic v1 Docker setup) the controller mount shows
# the full host hierarchy, and the root-level cpuacct.usage_percpu is
# host-wide — every node would report identical numbers. So the probe
# resolves this process's own cpuacct membership path from /proc/self/cgroup
# and joins it onto the mount root; only a "/" membership (private cgroup
# namespace, where the mount root IS the container) may read the root file.
# No cpuacct line at all means cgroup v2 — fall through to the thread dump.
_PERCORE_PROBE = (
    "rel=\"$(awk -F: '$2 ~ /(^|,)cpuacct(,|$)/ { print $3; exit }' /proc/self/cgroup"
    ' 2>/dev/null)"; '
    'if [ -n "$rel" ]; then '
    "for base in /sys/fs/cgroup/cpuacct /sys/fs/cgroup/cpu,cpuacct /sys/fs/cgroup; do "
    'if [ "$rel" = / ]; then f="$base/cpuacct.usage_percpu"; '
    'else f="$base$rel/cpuacct.usage_percpu"; fi; '
    'if [ -r "$f" ]; then echo PERCPU; cat "$f"; exit 0; fi; done; fi; '
    "echo THREADS; "
    # One cat for the whole thread dump — a per-thread cat loop costs one
    # fork/exec per thread per sample, which perturbs the very CPU numbers
    # being measured. 2>/dev/null absorbs threads exiting between glob and
    # read; the trailing `true` keeps that from failing the probe (the parser
    # rejects an empty dump).
    "cat /proc/[0-9]*/task/[0-9]*/stat 2>/dev/null; "
    "true"
)

# USER_HZ for /proc stat utime/stime ticks. Fixed at 100 on every Linux ABI
# the node images run (the syscall-visible constant, independent of kernel
# CONFIG_HZ); not worth an exec round trip to `getconf CLK_TCK` per sample.
_CLK_TCK = 100.0


def _parse_percore_probe(text: str):
    """Parse ``_PERCORE_PROBE`` output.

    Returns ``("percpu", {core_id: cpu_seconds})`` for the cgroup v1 counters,
    ``("threads", {tid: (cpu_seconds, core_id, starttime)})`` for the v2
    thread dump, or ``("", {})`` when the output is unrecognized. Malformed
    lines are skipped (threads exit between the shell glob and the cat; their
    stat lines vanish). ``starttime`` (ticks since boot) makes the thread's
    identity — tids are recycled, and a recycled tid must not be differenced
    against its predecessor's counters.
    """
    lines = text.splitlines()
    if not lines:
        return "", {}
    marker, body = lines[0].strip(), lines[1:]
    if marker == "PERCPU":
        cores: Dict[str, float] = {}
        for i, tok in enumerate(" ".join(body).split()):
            try:
                cores[str(i)] = int(tok) / 1e9
            except ValueError:
                return "", {}
        return ("percpu", cores) if cores else ("", {})
    if marker != "THREADS":
        return "", {}
    threads: Dict[str, tuple] = {}
    for line in body:
        # "<tid> (<comm>) <state> <ppid> ..." — comm may contain ") ", so
        # split on the LAST ") ". Fields after comm: utime is field 14,
        # starttime field 22, and processor field 39 (1-indexed per proc(5))
        # → offsets 11, 19, and 36.
        head, sep, rest = line.rpartition(") ")
        fields = rest.split()
        if not sep or len(fields) < 37:
            continue
        tid = head.split(" (", 1)[0]
        try:
            cpu_seconds = (int(fields[11]) + int(fields[12])) / _CLK_TCK
        except ValueError:
            continue
        threads[tid] = (cpu_seconds, fields[36], fields[19])
    return ("threads", threads) if threads else ("", {})


def _percore_percent(prev: tuple, cur: tuple, dt: float) -> Dict[str, float]:
    """Per-core CPU% over ``dt`` seconds from two ``_parse_percore_probe``
    results (mode, data). ``{}`` when the modes differ (baseline invalid) or
    no time elapsed. A percpu counter reset (container restart) clamps to
    zero rather than spiking. A thread is the same thread only if its tid AND
    starttime match the baseline — a recycled tid is a different thread whose
    counters must not be differenced, even when they happen to be larger."""
    (prev_mode, prev_data), (cur_mode, cur_data) = prev, cur
    if prev_mode != cur_mode or dt <= 0:
        return {}
    if cur_mode == "percpu":
        return {
            core: max(0.0, (seconds - prev_data[core]) / dt * 100.0)
            for core, seconds in cur_data.items()
            if core in prev_data
        }
    totals: Dict[str, float] = {}
    for tid, (seconds, core, started) in cur_data.items():
        prev_entry = prev_data.get(tid)
        if prev_entry is None or prev_entry[2] != started or prev_entry[0] > seconds:
            continue
        totals[core] = totals.get(core, 0.0) + (seconds - prev_entry[0])
    return {core: spent / dt * 100.0 for core, spent in totals.items()}


def _docker(*args: str, check: bool = False, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=timeout,
    )


def _signing_volume_for(data_volume: str) -> str:
    """The signing-record volume paired with the node whose data volume is
    ``data_volume``: kept apart so that removing the data volume leaves it."""
    return f"{data_volume.removesuffix('-data')}-signing"


def _compose(
    *args: str, compose_file: str, project_name: str, check: bool = False
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", "-p", project_name, "-f", compose_file, *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=300,
    )


def _daemon_diagnostics() -> str:
    """Capture a snapshot of docker daemon state for failure diagnostics.

    Used by ``_ensure_*`` helpers when their inspect-poll times out — the
    snapshot helps the next debugger understand WHY the daemon couldn't
    propagate the state we asked for (under load? resource cap hit?
    stale leftovers? wrong driver?). All probes are cheap (<100ms each)
    and only run on failure.
    """
    parts: List[str] = []

    nls = _docker(
        "network",
        "ls",
        "--format",
        "{{.Name}}\t{{.ID}}\t{{.Driver}}\t{{.Scope}}",
        timeout=5,
    )
    parts.append(f"docker network ls:\n{(nls.stdout or '(empty)').rstrip()}")

    ps = _docker(
        "ps",
        "-a",
        "--format",
        "{{.Names}}\t{{.Status}}\t{{.ID}}",
        timeout=5,
    )
    parts.append(f"\ndocker ps -a:\n{(ps.stdout or '(empty)').rstrip()}")

    info = _docker(
        "info",
        "--format",
        "Containers: {{.Containers}} (running: {{.ContainersRunning}}, "
        "paused: {{.ContainersPaused}}, stopped: {{.ContainersStopped}}) | "
        "Server: {{.ServerVersion}} | Kernel: {{.KernelVersion}} | "
        "OS: {{.OperatingSystem}}",
        timeout=5,
    )
    parts.append(f"\ndocker info: {(info.stdout or '(empty)').rstrip()}")

    return "\n".join(parts)


def _ensure_no_container(name: str, timeout: float = 30.0) -> None:
    """Force-remove a container by name and wait until the daemon agrees.

    Idempotent: no-op if no such container exists. After ``docker rm -f``
    returns, ``docker inspect`` is polled until it reports not-present.
    Eliminates the race where ``rm -f`` succeeds but the name is still
    claimed when a follow-up ``docker run --name`` references it.

    Timeout default is 30s — under daemon load, propagation can take
    >10s. On timeout, the original ``rm -f`` output is included in the
    error along with a daemon-state snapshot — so we can distinguish
    "rm returned 0 but propagation stalled" from "rm itself errored
    and we lost the cause."
    """
    rm = _docker("rm", "-f", name)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _docker("inspect", "--type", "container", name).returncode != 0:
            return
        time.sleep(0.1)
    raise RuntimeError(
        f"Container {name!r} still visible to docker daemon after rm -f "
        f"and {timeout}s wait.\n"
        f"docker rm -f returned: "
        f"returncode={rm.returncode}, "
        f"stdout={rm.stdout.strip()!r}, "
        f"stderr={rm.stderr.strip()!r}\n\n"
        f"Daemon state at timeout:\n{_daemon_diagnostics()}"
    )


def _archive_containers(names: Sequence[str], archive_dir: Path) -> None:
    """Write each container's ``docker logs`` to ``archive_dir/<name>.log``.

    For the deploy queues, which log to stdout only.
    """
    for name in names:
        dest = archive_dir / f"{name}.log"
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("w") as f:
                subprocess.run(
                    ["docker", "logs", name],
                    stdout=f,
                    stderr=subprocess.STDOUT,
                    check=False,
                    timeout=60,
                )
        except Exception as e:
            logger.warning("archiving %s failed: %s", name, e)


def _ensure_network(name: str, timeout: float = 30.0) -> None:
    """Ensure a docker network with ``name`` exists and is daemon-visible.

    Idempotent: creates if missing, accepts "already exists" silently.
    After the create call returns, ``docker network inspect`` is polled
    until consistently visible. Eliminates the race where ``network
    create`` reports success but a follow-up ``docker run --network``
    sees ``network not found``.

    Timeout default is 30s — same reasoning as ``_ensure_no_container``:
    daemon under load can take >10s to propagate. On timeout, the
    original create-step's output is included in the error along with
    a daemon-state snapshot — under heavy concurrent load
    ``docker network create`` has been observed returning 0 without
    effect, and the inspect-poll alone can't distinguish that from a
    plain propagation lag.
    """
    create = _docker("network", "create", name)
    if create.returncode != 0 and "already exists" not in (create.stderr or ""):
        raise RuntimeError(
            f"docker network create {name!r} failed "
            f"(returncode={create.returncode}, "
            f"stdout={create.stdout.strip()!r}, "
            f"stderr={create.stderr.strip()!r})"
        )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _docker("network", "inspect", name).returncode == 0:
            return
        time.sleep(0.1)
    raise RuntimeError(
        f"Network {name!r} not visible to docker daemon after create "
        f"and {timeout}s wait.\n"
        f"docker network create returned: "
        f"returncode={create.returncode}, "
        f"stdout={create.stdout.strip()!r}, "
        f"stderr={create.stderr.strip()!r}\n\n"
        f"Daemon state at timeout:\n{_daemon_diagnostics()}"
    )


def _docker_run(run_args: List[str], settle: float = 1.0) -> subprocess.CompletedProcess:
    """Run ``docker run`` with a single retry that repairs daemon state.

    Callers should set up preconditions via ``_ensure_no_container`` /
    ``_ensure_network``, but ``_docker_run`` does not trust them — the
    daemon's inspect-view and run-attach view diverge under contention
    (a network that ``docker network inspect`` confirms can still be
    invisible to ``docker run --network``).

    If the first attempt fails, the retry repairs the two known forms
    of state divergence before re-running:

    1. **Half-created container.** ``docker run`` reserves the
       container name early — before binding ports or attaching the
       network — so late failures leave a Created-state container
       holding the name. Force-remove by ``--name`` from ``run_args``.

    2. **Network not found despite inspect claim.** When the first
       attempt's stderr says "network ... not found", ``docker network
       rm`` + ``docker network create`` are issued for the
       ``--network`` value in ``run_args``. ``rm`` is a no-op if other
       containers are attached (e.g. shard network in ``add_node``) —
       harmless, since the retry will then surface the same error.

    The first attempt's stderr is preserved in the returned
    ``CompletedProcess`` so callers see the real cause instead of a
    retry artifact.
    """
    result = _docker(*run_args)
    if result.returncode == 0:
        return result

    first_err = (result.stderr or "(no stderr from first attempt)").strip()
    first_err_lc = first_err.lower()

    container_name: Optional[str] = None
    network_name: Optional[str] = None
    try:
        container_name = run_args[run_args.index("--name") + 1]
    except (ValueError, IndexError):
        pass
    try:
        network_name = run_args[run_args.index("--network") + 1]
    except (ValueError, IndexError):
        pass

    network_missing = "network" in first_err_lc and "not found" in first_err_lc

    time.sleep(settle)
    if container_name is not None:
        _ensure_no_container(container_name)
    if network_missing and network_name is not None:
        _docker("network", "rm", network_name)
        _ensure_network(network_name)

    retry = _docker(*run_args)
    if retry.returncode == 0:
        return retry

    retry_err = (retry.stderr or "(no stderr from retry)").strip()
    repair_notes = []
    if container_name is not None:
        repair_notes.append(f"cleaned {container_name!r}")
    if network_missing and network_name is not None:
        repair_notes.append(f"recreated network {network_name!r}")
    repair_summary = ", ".join(repair_notes) if repair_notes else "no repair"
    return subprocess.CompletedProcess(
        args=retry.args,
        returncode=retry.returncode,
        stdout=retry.stdout,
        stderr=(
            f"--- first attempt ---\n{first_err}\n"
            f"--- retry (after {repair_summary}) ---\n{retry_err}"
        ),
    )


_LOG_READ_BACKOFF = (0.2, 0.4, 0.8, 1.6, 2.0)


class DockerNodeHandle:
    """Handle to a Docker container created by DockerProvider."""

    def __init__(
        self,
        name: str,
        ports: PortMapping,
        network: str,
        role: NodeRole,
        identity: Optional[ValidatorIdentity] = None,
        volume_name: Optional[str] = None,
    ) -> None:
        self._name = name
        self._ports = ports
        self._network = network
        self._role = role
        self._identity = identity
        self._volume_name = volume_name
        # per_core_cpu_percent baseline: (mode, data, monotonic_time)
        self._percore_prev: Optional[tuple] = None
        self._file_logs_seen = False

    def write_first_use(self, filename: str, content: str) -> None:
        _docker(
            "exec",
            self.name,
            "sh",
            "-ec",
            'cd /var/lib/rnode; umask 077; printf "%s" "$2" > "$1.tmp"; mv "$1.tmp" "$1"',
            "sh",
            filename,
            content,
            check=True,
        )

    @property
    def volume_name(self) -> Optional[str]:
        return self._volume_name

    @property
    def name(self) -> str:
        return self._name

    @property
    def ports(self) -> PortMapping:
        return self._ports

    @property
    def grpc_host(self) -> str:
        return "localhost"

    @property
    def network_name(self) -> str:
        return self._network

    @property
    def role(self) -> NodeRole:
        return self._role

    @property
    def identity(self) -> Optional[ValidatorIdentity]:
        return self._identity

    # Directory inside every container where the node writes its structured
    # log. Older appenders use "node.log.<date>"; the bounded writer renames
    # "node.log" to a numbered predecessor and opens a new "node.log".
    # Read the whole uncompressed inventory, not just the live file.
    _LOG_DIR = "/var/lib/rnode/logs"
    _LOG_GLOB = "node.log*"

    def _log_files_newest_first(self) -> list:
        """Uncompressed log files in the container, newest first ([] if none)."""
        listing = _docker(
            "exec", self._name, "sh", "-c", f"ls -1t {self._LOG_DIR}/{self._LOG_GLOB} 2>/dev/null"
        )
        if listing.returncode != 0:
            return []
        files = [
            line.strip()
            for line in (listing.stdout or "").splitlines()
            # .gz predecessors are not readable by `cat`; the live file and its
            # uncompressed siblings carry the window diagnostics need.
            if line.strip() and not line.strip().endswith(".gz")
        ]
        # The bounded writer's live file is always newest, including when it
        # is empty or its mtime ties a predecessor immediately after rotation.
        return sorted(files, key=lambda p: Path(p).name == "node.log", reverse=True)

    def logs(self, tail: Optional[int] = None) -> str:
        """Return the node's log content.

        Reads the rotated files written by the node's file sink
        (``NODE_LOG_SINK_ARGS``: ``--log-sink=file``), oldest-first so the result is chronological.
        Falls back to ``docker logs`` (stdout/stderr buffer) only when no log
        file exists — the startup-failure case where the node crashed before
        the file sink opened. After a file-logging node exits, copy its files
        and append stdout/stderr so panic output remains visible.
        """
        for pause in (0, *_LOG_READ_BACKOFF):
            time.sleep(pause)
            files = self._log_files_newest_first()
            if files:
                self._file_logs_seen = True
                result = _docker("exec", self._name, "cat", *reversed(files))
                if result.returncode != 0:
                    continue
                text = result.stdout or ""
            elif self._file_logs_seen:
                # A missing inventory after the file sink opened is a read
                # failure, not permission to change to a different log stream.
                continue
            elif self.exit_code() is not None:
                # Exec cannot list a stopped container's files; that is not
                # evidence the file sink never opened.
                text = self._stopped_logs(require_files=False)
                break
            else:
                fallback = _docker("logs", self._name)
                if fallback.returncode != 0:
                    continue
                text = (fallback.stdout or "") + (fallback.stderr or "")
            # Rotation can rename node.log AFTER ls but BEFORE cat: cat then
            # succeeds on the fresh file alone, and the read silently drops the
            # renamed file. Verify even a successful/empty read, including the
            # first rotation (where the live path still exists and cat reports
            # no error).
            if files == self._log_files_newest_first():
                break
        else:
            if self.exit_code() is not None:
                text = self._stopped_logs(require_files=self._file_logs_seen)
            else:
                raise RuntimeError(f"Could not read a stable log inventory for {self._name}")
        if tail:
            lines = text.splitlines()
            text = "\n".join(lines[-tail:])
        return text

    def _stopped_logs(self, require_files: bool) -> str:
        """Keep the file prefix and append crash output from a stopped container.

        Docker exec cannot run after exit. Docker cp still reads the files.
        Panic output goes to stderr independently of the node's configured
        file sink; Docker's timestamps place it in the log scan window. With
        ``require_files`` unset, a container whose log directory does not
        exist (it exited before opening the file sink) yields its stdout/stderr
        alone; any other copy failure is an error.
        """
        with tempfile.TemporaryDirectory(prefix="node-stopped-logs-") as directory:
            copied = _docker("cp", f"{self._name}:{self._LOG_DIR}/.", directory)
            never_opened = not require_files and "Could not find the file" in (copied.stderr or "")
            if copied.returncode != 0 and not never_opened:
                raise RuntimeError(
                    f"Could not copy file logs from stopped container {self._name}: "
                    f"{(copied.stderr or '').strip()}"
                )
            files = [p for p in Path(directory).glob(self._LOG_GLOB) if not p.name.endswith(".gz")]
            if not files and require_files:
                raise RuntimeError(f"No file logs copied from stopped container {self._name}")
            # Match ls -t's mtime order and filename tie-break, with node.log
            # always newest, just as in _log_files_newest_first.
            files.sort(key=lambda p: p.name)
            files.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
            files.sort(key=lambda p: p.name == "node.log", reverse=True)
            text = "".join(p.read_text(errors="replace") for p in reversed(files))
        crash = _docker("logs", "--timestamps", self._name, check=True)
        if text and not text.endswith("\n"):
            text += "\n"
        return text + (crash.stdout or "") + (crash.stderr or "")

    def archive_log(self, dest_path: Path) -> None:
        """Persist the node's complete log to ``dest_path``.

        Tries ``docker cp`` from the file sink first (works on running
        and stopped containers). Falls back to ``docker logs`` redirect
        when the file does not exist — ensures startup-failure output
        is always captured even when the node crashed before the file
        sink was opened. Always produces a file so
        ``actions/upload-artifact@v4`` never silently drops the entry.
        """
        try:
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            # Rotation means there is no single file to copy; concatenate the
            # uncompressed set oldest-first so the archive is chronological and
            # complete rather than one rotation slice.
            files = self._log_files_newest_first()
            copied = False
            if files:
                with dest_path.open("w") as f:
                    cat_result = subprocess.run(
                        ["docker", "exec", self._name, "cat", *reversed(files)],
                        stdout=f,
                        stderr=subprocess.DEVNULL,
                        check=False,
                        timeout=120,
                    )
                copied = cat_result.returncode == 0 and dest_path.stat().st_size > 0
            if not copied:
                with dest_path.open("w") as f:
                    subprocess.run(
                        ["docker", "logs", self._name],
                        stdout=f,
                        stderr=subprocess.STDOUT,
                        check=False,
                        timeout=30,
                    )
        except Exception as e:
            logger.warning("DockerNodeHandle.archive_log: %s failed: %s", self._name, e)
            try:
                dest_path.write_text(
                    f"archive_log: exception raised: {e!r}\n  container name: {self._name}\n"
                )
            except Exception:
                pass

    def is_running(self) -> bool:
        result = _docker("inspect", "-f", "{{.State.Status}}", self._name)
        if result.returncode != 0:
            return False
        return (result.stdout or "").strip() == "running"

    def p2p_address(self) -> Tuple[str, int]:
        return ("127.0.0.1", self._ports.protocol)

    def tls_certificate(self) -> bytes:
        result = subprocess.run(
            ["docker", "exec", self._name, "cat", "/var/lib/rnode/node.certificate.pem"],
            capture_output=True,
            check=False,
            timeout=30,
        )
        if result.returncode != 0:
            stderr = (result.stderr or b"").decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"reading the TLS certificate of {self._name} failed "
                f"(rc={result.returncode}): {stderr}"
            )
        return result.stdout

    @property
    def p2p_reply_host(self) -> str:
        # The host is reachable from a container at its network's gateway
        # only with native Linux Docker networking.
        result = _docker(
            "network", "inspect", "-f", "{{range .IPAM.Config}}{{.Gateway}} {{end}}", self._network
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"docker network inspect {self._network} failed: {(result.stderr or '').strip()}"
            )
        gateways = (result.stdout or "").split()
        if not gateways:
            raise RuntimeError(f"docker network {self._network} has no IPAM gateway")
        return gateways[0]

    def restart(self) -> None:
        _docker("restart", self._name, check=True)

    def pause(self) -> None:
        _docker("pause", self._name, check=True)

    def unpause(self) -> None:
        _docker("unpause", self._name, check=True)

    def exit_code(self) -> Optional[int]:
        """Return the container's exit code, or None if still running."""
        result = _docker("inspect", "-f", "{{.State.ExitCode}}|{{.State.Status}}", self._name)
        if result.returncode != 0:
            return None
        parts = (result.stdout or "").strip().split("|")
        if len(parts) == 2 and parts[1] in ("exited", "dead"):
            try:
                return int(parts[0])
            except ValueError:
                return None
        return None

    def wait_for_exit(self, timeout: int = 180) -> Optional[int]:
        """Wait for the container to exit. Returns exit code or None on timeout.

        Uses ``docker wait`` — a daemon-blocking RPC that returns precisely
        when the container exits, analogous to ``proc.wait()`` for a local
        process. This avoids the polling race the previous implementation
        had: it inspected ``State.Status`` and bailed early when the
        container was momentarily in a transitional state (``created``,
        ``removing``, ``restarting``) or when ``docker inspect`` transiently
        failed under daemon contention, causing the function to return
        ``None`` long before the timeout deadline.
        """
        try:
            result = _docker("wait", self._name, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        if result.returncode != 0:
            return None
        try:
            return int(result.stdout.strip())
        except ValueError:
            return None

    def resource_usage(self) -> dict:
        """Return current memory and CPU usage from docker stats."""
        result = _docker(
            "stats",
            "--no-stream",
            "--format",
            "{{.MemUsage}}|{{.CPUPerc}}|{{.MemPerc}}",
            self._name,
        )
        if result.returncode != 0:
            return {"memory_mb": 0, "cpu_percent": 0, "memory_limit_mb": 0}
        parts = (result.stdout or "").strip().split("|")
        if len(parts) != 3:
            return {"memory_mb": 0, "cpu_percent": 0, "memory_limit_mb": 0}
        try:
            # MemUsage format: "123.4MiB / 7.748GiB"
            mem_parts = parts[0].split("/")
            mem_used = mem_parts[0].strip()
            mem_limit = mem_parts[1].strip() if len(mem_parts) > 1 else "0"
            cpu = parts[1].strip().rstrip("%")
            return {
                "memory_mb": _parse_mem(mem_used),
                "cpu_percent": float(cpu),
                "memory_limit_mb": _parse_mem(mem_limit),
            }
        except (ValueError, IndexError):
            return {"memory_mb": 0, "cpu_percent": 0, "memory_limit_mb": 0}

    def per_core_cpu_percent(self) -> Dict[str, float]:
        """Instantaneous per-core CPU% (core id -> % of that core) since the
        previous call.

        Feeds the soak dashboard's node × core heatmap (BACKLOG-FI-003 in
        f1r3node-rust): real core rows instead of the aggregate-only "all"
        row. The first call establishes the baseline and returns ``{}``, as
        does any failed probe — per-core sampling is best-effort telemetry
        and must never affect the run. A failed probe keeps the previous
        baseline, so the next successful sample simply averages over the
        longer interval.
        """
        try:
            result = _docker("exec", self._name, "sh", "-c", _PERCORE_PROBE, timeout=15)
        except Exception:  # noqa: BLE001 — best-effort telemetry
            return {}
        now = time.monotonic()
        if result.returncode != 0:
            return {}
        mode, data = _parse_percore_probe(result.stdout or "")
        if not mode:
            return {}
        prev = self._percore_prev
        self._percore_prev = (mode, data, now)
        if prev is None:
            return {}
        prev_mode, prev_data, prev_t = prev
        return _percore_percent((prev_mode, prev_data), (mode, data), now - prev_t)

    def stop(self) -> None:
        # 30s grace period (vs Docker's 10s default) — rnode needs time to
        # flush LMDB state to disk under load. Tests that recreate against
        # the same volume (e.g. token-config drift) rely on this.
        _docker("stop", "-t", "30", self._name)

    def start(self) -> None:
        _docker("start", self._name, check=True)

    def _volume_at(self, destination: str) -> str:
        """The named volume mounted at ``destination`` in this container."""
        result = _docker(
            "inspect",
            "-f",
            f'{{{{range .Mounts}}}}{{{{if eq .Destination "{destination}"}}}}'
            f"{{{{.Name}}}}{{{{end}}}}{{{{end}}}}",
            self._name,
            check=True,
        )
        volume = result.stdout.strip()
        if not volume:
            raise RuntimeError(f"{self._name} mounts no named volume at {destination}")
        return volume

    def wipe(self, keep_signing_record: bool) -> None:
        """Empty a stopped node's data volume, and its signing-record volume
        unless kept. Only the named volumes are mounted, so the conf, genesis
        and certificate files bound into the data directory stay."""
        state = _docker("inspect", "-f", "{{.State.Running}}", self._name, check=True)
        if state.stdout.strip() != "false":
            raise RuntimeError(f"{self._name} must be stopped before its data is wiped")
        destinations = [_NODE_DATA_DIR] + ([] if keep_signing_record else [SIGNING_RECORD_DIR])
        for destination in destinations:
            _docker(
                "run",
                "--rm",
                "--user",
                "root",
                "-v",
                f"{self._volume_at(destination)}:/wiped",
                "--entrypoint",
                "find",
                resolve_node_image(),
                "/wiped",
                "-mindepth",
                "1",
                "-delete",
                check=True,
            )

    def remove(self) -> None:
        _docker("rm", "-f", self._name)

    @classmethod
    def from_container(
        cls, container_name: str, client_container: Optional[str] = None
    ) -> "DockerNodeHandle":
        """Build a handle for an already-running container by inspecting it.

        Used by :py:meth:`DockerProvider.adopt_session` to wrap containers
        that were created by a previous pytest session (via ``--keep-running``)
        and are being reused now. Extracts the host port mapping and the
        attached network from ``docker inspect``.

        Role is derived from the container name suffix:
        ``rnode.test.{session_id}.{role}`` → role (``boot``/``validator{N}``/``readonly``).
        ``client_container``, when set, is the deploy queue that serves this
        node's client ports (gRPC external and HTTP).
        """
        # Verify the container exists
        check = _docker("inspect", "-f", "{{.State.Status}}", container_name)
        if check.returncode != 0:
            raise ValueError(f"container {container_name!r} not found")

        # Role from name suffix
        parts = container_name.split(".")
        if len(parts) < 4 or parts[0] != "rnode" or parts[1] != "test":
            raise ValueError(
                f"unexpected container name {container_name!r} — "
                "expected rnode.test.{session}.{role}"
            )
        role_suffix = parts[-1]
        if role_suffix == "boot":
            role = NodeRole.BOOTSTRAP
        elif role_suffix == "readonly":
            role = NodeRole.READONLY
        elif role_suffix.startswith("validator"):
            role = NodeRole.VALIDATOR
        elif role_suffix.startswith("standalone"):
            role = NodeRole.STANDALONE
        elif role_suffix.startswith("joiner"):
            role = NodeRole.JOINER
        else:
            raise ValueError(f"unrecognized role suffix {role_suffix!r} in {container_name!r}")

        # Port mapping: inspect each internal port
        ports = _inspect_port_mapping(container_name, client_container)

        # Network name: first network attached (we expect exactly one)
        net_result = _docker(
            "inspect",
            "-f",
            "{{range $k, $_ := .NetworkSettings.Networks}}{{$k}} {{end}}",
            container_name,
        )
        networks = (net_result.stdout or "").strip().split()
        network = networks[0] if networks else ""

        # Volume name follows framework convention (not recoverable from inspect
        # reliably; best-effort for cleanup hooks that need it).
        session_id = parts[2]
        volume_name = f"test-{session_id}-{role_suffix}-data"

        return cls(
            name=container_name,
            ports=ports,
            network=network,
            role=role,
            identity=None,
            volume_name=volume_name,
        )


def _inspect_port_mapping(
    container_name: str, client_container: Optional[str] = None
) -> PortMapping:
    """Read the host ports that map to each internal 40400-40405 port.

    With ``client_container``, the client ports (40401, 40403) come from that
    container, the deploy queue in front of this node.
    """
    internal_ports = (40400, 40401, 40402, 40403, 40404, 40405)
    host_ports: Dict[int, int] = {}
    for iport in internal_ports:
        source = (
            client_container if client_container and iport in (40401, 40403) else container_name
        )
        result = _docker("port", source, f"{iport}/tcp")
        line = (result.stdout or "").strip().splitlines()
        if not line:
            raise ValueError(
                f"container {source!r} has no host mapping for "
                f"internal port {iport} — was it started by this framework?"
            )
        # Format: "0.0.0.0:41234"  (may include IPv6 line; take IPv4)
        ipv4 = next(
            (entry for entry in line if ":" in entry and not entry.startswith("[")), line[0]
        )
        host_ports[iport] = int(ipv4.rsplit(":", 1)[1])
    return PortMapping(
        protocol=host_ports[40400],
        grpc_ext=host_ports[40401],
        grpc_int=host_ports[40402],
        http=host_ports[40403],
        discovery=host_ports[40404],
        admin=host_ports[40405],
    )


def _parse_mem(s: str) -> float:
    """Parse Docker memory string like '123.4MiB' or '7.748GiB' to MB."""
    s = s.strip()
    if s.endswith("GiB"):
        return float(s[:-3]) * 1024
    if s.endswith("MiB"):
        return float(s[:-3])
    if s.endswith("KiB"):
        return float(s[:-3]) / 1024
    if s.endswith("B"):
        return float(s[:-1]) / (1024 * 1024)
    return 0


class DockerProvider:
    """Creates and destroys Docker-based test infrastructure.

    Shard resources use per-shard scopes (``{session_id}-s{n}``) so
    sequential shards in one session share no names and no network;
    session-level prefixes still separate parallel sessions.
    """

    def __init__(
        self,
        port_allocator: PortAllocator,
        registry: DockerCleanupRegistry,
        timeouts: TimeoutHierarchy,
        paths: Optional[ResourcePaths] = None,
    ) -> None:
        self._ports = port_allocator
        self._registry = registry
        self._timeouts = timeouts
        self._paths = paths or ResourcePaths.resolve()
        self._session_id = registry.session_id
        self._standalone_counter = 0
        self._shard_counter = 0
        self._active_handles: list = []
        self._retired_log_snapshots: List[RetiredLogSnapshot] = []
        # Deploy queue containers by compose project. They are not nodes, so
        # they have no handles; teardown archives and removes them by name.
        self._shard_queues: Dict[str, List[str]] = {}

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def keep_running(self) -> bool:
        return self._registry.keep_running

    @property
    def node_logs_available(self) -> bool:
        return True

    @property
    def keep_on_failure(self) -> bool:
        return self._registry.keep_on_failure

    @property
    def _archive_dir(self) -> Path:
        """Root directory for per-session log archival.

        Resolved once via :py:func:`archive_root_for`; tied to this
        provider's session id. Per-shard / standalone / leftover paths
        are formed by joining a subdir onto this.
        """
        return archive_root_for(self._paths.integration_tests, self._session_id)

    @property
    def active_handles(self) -> list:
        return list(self._active_handles)

    def host_process_guardian_token(self) -> Optional[str]:
        """Docker nodes are cgroup-capped containers, not host processes — host
        protection is delegated to the container runtime, so there is no
        out-of-process guardian (the in-process RSS ceiling still applies)."""
        return None

    @property
    def monitor_output_dir(self) -> Optional[Path]:
        """Monitor artifacts land in the per-session archive dir.

        The monitor runs host-side (sampling ``docker stats``), so nothing
        about containerized nodes prevents host-visible output. Returning
        ``None`` here silently disabled BOTH the resource/metrics CSV
        time-series (soak per-node RSS attribution joined against them) and
        the ``host-protection-breach.txt`` marker channel on docker
        iterations — the 2026-08-04 soak breach (f1r3node-rust run
        30880995655) had to be attributed from the teardown peak/avg table
        alone. The archive dir is the same host-visible per-session
        location the log archival uses, so CI's integration-tests tree
        capture picks these up with no extra wiring."""
        return self._archive_dir

    @property
    def retired_log_snapshots(self) -> List[RetiredLogSnapshot]:
        return list(self._retired_log_snapshots)

    def clear_retired_log_snapshots(self) -> None:
        self._retired_log_snapshots.clear()

    # ── Shard lifecycle ─────────────────────────────────────────────

    def create_shard(
        self, config: ShardConfig, wait_running: bool = True
    ) -> List[DockerNodeHandle]:
        """Create a full shard via docker compose.

        Generates genesis, compose file, runs ``docker compose up -d``.
        If ``wait_running`` is True (default), waits for all nodes to
        reach Running state. Set False for tests expecting startup failure.

        Returns handles in order: [boot, validator1, ..., readonly].
        """
        genesis_dir = generate_genesis(config, self._paths, self._registry)

        # Allocate ports: boot + N validators + optional readonly
        roles = ["boot"] + [f"validator{i + 1}" for i in range(len(config.bonds))]
        if config.include_readonly:
            roles.append("readonly")

        port_map: Dict[str, PortMapping] = {}
        for role in roles:
            port_map[role] = self._ports.allocate()

        # Per-shard scope: container names AND the network carry the shard
        # ordinal, so sequential shards in one session can never touch each
        # other — a container that outlives its test keeps its own DNS name
        # on its own network, and a fresh boot resolves nobody's ghosts.
        # Session-scoped names let a leaked joiner feed a later shard's
        # boot foreign blocks through a reused name on the shared network
        # (CI run 32588262605: six prior shards' readonly identities at one
        # name; the lifecycle shard adopted foreign history and wedged).
        self._shard_counter += 1
        shard_scope = f"{self._session_id}-s{self._shard_counter}"

        compose_path = generate_compose(
            config=config,
            genesis_dir=genesis_dir,
            port_assignments=port_map,
            scope=shard_scope,
            paths=self._paths,
            registry=self._registry,
        )

        # Per-test compose project name. Each call to create_shard gets a
        # unique project, so tests on the same xdist worker can't leave
        # stale state in each other's compose project (e.g. a container
        # ID that one test's teardown removed but another test's compose
        # still references — surfaces as "Container ... Recreate" /
        # "No such container" on the next compose up).
        project_name = f"test-{shard_scope}"

        if first_use_enabled():
            existing = set(_docker("volume", "ls", "-q", check=True).stdout.splitlines())
            if any(f"{project_name}_{role}-data" in existing for role in roles):
                raise RuntimeError("First-use requires fresh shard volumes")

        # Start all services. Retry on Docker-on-Mac transient network race
        # (network just created but daemon reports "not found" when attaching
        # the first container) — clean up the partial state and try again.
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            result = _compose("up", "-d", compose_file=compose_path, project_name=project_name)
            if result.returncode == 0:
                break

            stderr = result.stderr or ""
            transient_network_race = (
                "failed to set up container networking" in stderr and "not found" in stderr
            )
            if not transient_network_race or attempt == max_attempts:
                logger.error("docker compose up failed: %s", stderr)
                raise RuntimeError(f"docker compose up failed: {stderr}")

            logger.warning(
                "docker compose up hit transient network race (attempt %d/%d), "
                "tearing down and retrying",
                attempt,
                max_attempts,
            )
            _compose(
                "down",
                "--volumes",
                "--remove-orphans",
                compose_file=compose_path,
                project_name=project_name,
            )
            import time

            time.sleep(2)

        # Build handles
        handles: List[DockerNodeHandle] = []
        boot_handle = DockerNodeHandle(
            name=f"rnode.test.{shard_scope}.boot",
            ports=port_map["boot"],
            network=f"f1r3fly-test-{shard_scope}",
            role=NodeRole.BOOTSTRAP,
        )
        handles.append(boot_handle)

        for idx, (identity, _) in enumerate(config.bonds):
            role_name = f"validator{idx + 1}"
            handles.append(
                DockerNodeHandle(
                    name=f"rnode.test.{shard_scope}.{role_name}",
                    ports=port_map[role_name],
                    network=f"f1r3fly-test-{shard_scope}",
                    role=NodeRole.VALIDATOR,
                    identity=identity,
                )
            )

        if config.include_readonly:
            handles.append(
                DockerNodeHandle(
                    name=f"rnode.test.{shard_scope}.readonly",
                    ports=port_map["readonly"],
                    network=f"f1r3fly-test-{shard_scope}",
                    role=NodeRole.READONLY,
                )
            )

        queues = (
            [
                f"rnode.test.{shard_scope}.{deploy_queue_key(idx + 1)}"
                for idx in range(len(config.bonds))
            ]
            if config.deploy_queue
            else []
        )
        archive_dir = self._archive_dir / f"shard{self._shard_counter}"

        register_fresh_shard(handles)
        # Wait for all nodes to reach Running state
        if wait_running:
            wait_for_handles_or_archive(
                handles,
                archive_dir,
                self._timeouts.node_startup,
                protocol_version=self._paths.protocol_version,
            )
            try:
                confirm_fresh_validators(boot_handle, handles[1:])
                wait_for_deploy_queues(
                    [
                        f"http://{h.grpc_host}:{h.ports.http}/queue/status"
                        for h in handles
                        if queues and h.role == NodeRole.VALIDATOR
                    ],
                    self._timeouts.node_startup,
                )
            except Exception:
                archive_handles(handles, archive_dir)
                _archive_containers(queues, archive_dir)
                raise

        # Store compose path for teardown, keyed per shard: keying by
        # session let a second live shard overwrite the first's record,
        # orphaning its compose project at teardown.
        self._compose_files = getattr(self, "_compose_files", {})
        self._compose_files[project_name] = (compose_path, project_name, genesis_dir)
        self._shard_queues[project_name] = queues

        self._active_handles.extend(handles)
        logger.info(
            "Shard created: %d nodes (%s)",
            len(handles),
            ", ".join(h.name.split(".")[-1] for h in handles),
        )
        return handles

    def destroy_shard(self, handles: Sequence[DockerNodeHandle]) -> None:
        """Destroy a shard — compose down with volumes.

        Snapshots each handle's log into the retired bucket before the
        compose teardown so the autouse forbidden-pattern scanner sees
        them — the scanner runs after the test's ``finally:
        shard.destroy()`` returns and the live handles are gone by then.
        Symmetric to the per-handle snapshot in ``remove_node`` used by
        ``add_joiner`` / ``add_observer``.
        """
        for h in handles:
            read_error = None
            try:
                snapshot_text = h.logs()
            except Exception as exc:
                snapshot_text = ""
                read_error = str(exc)
            self._retired_log_snapshots.append(
                RetiredLogSnapshot(name=h.name, log_text=snapshot_text, read_error=read_error)
            )
            if h in self._active_handles:
                self._active_handles.remove(h)
        if self.keep_running:
            logger.info("Shard kept running (--keep-running)")
            return
        if self.keep_on_failure and current_test_failed():
            self._registry.preserved_on_failure = True
            logger.warning(
                "Shard PRESERVED (--keep-on-failure; test failed). Run "
                "`shardctl test-reset` when done inspecting."
            )
            return

        # Derive this shard's scope from its own handles — the provider
        # counter has moved on if another shard was created since.
        scope = (
            handles[0].network_name.removeprefix("f1r3fly-test-")
            if handles
            else f"{self._session_id}-s{self._shard_counter}"
        )
        ordinal = scope.rsplit("-s", 1)[-1]
        shard_key = f"test-{scope}"
        queues = self._shard_queues.pop(shard_key, [])
        archive_handles(handles, self._archive_dir / f"shard{ordinal}")
        _archive_containers(queues, self._archive_dir / f"shard{ordinal}")

        compose_files = getattr(self, "_compose_files", {})
        try:
            if shard_key in compose_files:
                compose_path, project_name, genesis_dir = compose_files.pop(shard_key)
                _compose(
                    "down",
                    "--volumes",
                    "--remove-orphans",
                    compose_file=compose_path,
                    project_name=project_name,
                )
            else:
                for handle in handles:
                    handle.remove()
            # Verified teardown: compose down covers the project's own
            # containers, but joiners and observers were docker-run'd
            # outside the project — force-remove every handle by name and
            # wait until the daemon agrees, so a leak is impossible to
            # miss. Idempotent for containers compose already removed.
            for handle in handles:
                _ensure_no_container(handle.name)
            for queue in queues:
                _ensure_no_container(queue)
        finally:
            # Hand the port blocks back even when teardown raises midway
            # — a block whose container survived stays bind-probe busy,
            # so releasing it is safe, while NOT releasing on the error
            # path would leak the whole shard's blocks for the session
            # (the exhaustion defect this fix exists for).
            for handle in handles:
                self._ports.release(handle.ports)

        logger.info("Shard destroyed")

    # ── Standalone lifecycle ────────────────────────────────────────

    def _create_signing_volume(self, data_volume: str) -> None:
        """Create and register the signing-record volume of a new node with a
        validator key; recreating the node reuses it."""
        signing_volume = _signing_volume_for(data_volume)
        _docker("volume", "create", signing_volume, check=False)
        self._registry.register_volume(signing_volume)

    @staticmethod
    def _copy_signing_record(source: "DockerNodeHandle", data_volume: str, image: str) -> None:
        """Copy ``source``'s signing record into the signing-record volume of
        the node whose data volume is ``data_volume``. ``source``'s volumes are
        mounted from its container, however the shard named them. ``source``
        must sign nothing while the copy is made."""
        result = _docker(
            "run",
            "--rm",
            "--user",
            "root",
            "--volumes-from",
            f"{source.name}:ro",
            "-v",
            f"{_signing_volume_for(data_volume)}:/to",
            "--entrypoint",
            "cp",
            image,
            SIGNING_RECORD_PATH,
            "/to/record",
        )
        if result.returncode != 0:
            raise RuntimeError(f"copying {source.name}'s signing record failed: {result.stderr}")

    @staticmethod
    def _signing_record_args(data_volume: Optional[str]) -> List[str]:
        """``docker run`` arguments mounting a node's signing-record volume:
        the one paired with its named data volume, or an anonymous one beside
        an anonymous data volume."""
        mount = (
            f"{_signing_volume_for(data_volume)}:{SIGNING_RECORD_DIR}"
            if data_volume
            else SIGNING_RECORD_DIR
        )
        return ["-v", mount, "-e", f"SIGNING_RECORD_PATH={SIGNING_RECORD_PATH}"]

    def create_standalone(
        self,
        config: NodeConfig,
        wait_running: bool = True,
        volume_name: Optional[str] = None,
        use_shard_conf: bool = False,
    ) -> DockerNodeHandle:
        """Create a standalone node via docker run.

        Args:
            config: Node configuration with CLI flags/options.
            wait_running: If True (default), wait for the node to reach
                Running state. Set False for tests that expect startup failure.
            volume_name: If provided, use a named volume for /var/lib/rnode
                instead of an anonymous volume. The volume persists across
                container recreations (used for restart-drift tests).
            use_shard_conf: If True, mount rust.conf (shard config) and
                shard genesis files instead of standalone-dev.conf. Used for
                observers joining a standalone baseline.
        """
        ports = self._ports.allocate()
        self._standalone_counter += 1
        suffix = self._standalone_counter
        container_name = f"rnode.test.{self._session_id}.standalone{suffix}"
        network_name = f"f1r3fly-test-{self._session_id}-standalone{suffix}"

        _ensure_network(network_name)
        self._registry.register_network(network_name)

        # Build CLI args from config
        extra_cli: List[str] = []
        for flag in sorted(config.cli_flags):
            extra_cli.append(flag)
        for k, v in sorted(config.cli_options.items()):
            extra_cli.append(f"{k}={v}" if v else k)

        image = resolve_node_image()

        # Always use named volumes so cleanup can find them
        if not volume_name:
            volume_name = f"test-{self._session_id}-standalone{suffix}-data"
        _docker("volume", "create", volume_name, check=False)
        self._registry.register_volume(volume_name)
        self._create_signing_volume(volume_name)
        volume_arg = f"{volume_name}:/var/lib/rnode"

        # Config file selection
        if use_shard_conf:
            conf_path = self._paths.rust_conf
            wallets_path = self._paths.genesis_wallets
            bonds_path = self._paths.genesis_bonds
        else:
            conf_path = self._paths.standalone_conf
            wallets_path = self._paths.standalone_wallets
            bonds_path = self._paths.standalone_bonds

        run_args = [
            "run",
            "-d",
            "--rm=false",
            "--user",
            "root",
            *_NODE_PORT_RESERVATION_ARGS,
            *_NODE_LOG_OPTS,
            "--name",
            container_name,
            "--network",
            network_name,
            "--network-alias",
            container_name,
            "-v",
            volume_arg,
            *self._signing_record_args(volume_name),
            "-v",
            f"{conf_path}:/var/lib/rnode/rnode.conf:ro",
            "-v",
            f"{wallets_path}:/var/lib/rnode/genesis/wallets.txt:ro",
            "-v",
            f"{bonds_path}:/var/lib/rnode/genesis/bonds.txt:ro",
        ]

        # Mount bootstrap TLS certs when using shard conf so joiners can
        # connect using the known BOOTSTRAP_NODE_ID
        if use_shard_conf:
            run_args.extend(
                [
                    "-v",
                    f"{self._paths.certs_dir}/bootstrap/node.certificate.pem:/var/lib/rnode/node.certificate.pem:ro",
                    "-v",
                    f"{self._paths.certs_dir}/bootstrap/node.key.pem:/var/lib/rnode/node.key.pem:ro",
                ]
            )

        run_args.extend(
            [
                "-p",
                f"{ports.protocol}:40400",
                "-p",
                f"{ports.grpc_ext}:40401",
                "-p",
                f"{ports.grpc_int}:40402",
                "-p",
                f"{ports.http}:40403",
                "-p",
                f"{ports.discovery}:40404",
                "-p",
                f"{ports.admin}:40405",
                image,
                *NODE_LOG_SINK_ARGS,
                "run",
                "-s",
                f"--host={container_name}",
                f"--validator-private-key={_BOOTSTRAP_PRIVATE_KEY}",
                "--allow-private-addresses",
                *extra_cli,
            ]
        )

        _ensure_no_container(container_name)
        result = _docker_run(run_args)
        if result.returncode != 0:
            raise RuntimeError(f"docker run failed: {result.stderr}")

        self._registry.register_container(container_name)

        handle = DockerNodeHandle(
            name=container_name,
            ports=ports,
            network=network_name,
            role=NodeRole.STANDALONE,
            volume_name=volume_name,
        )

        if wait_running:
            wait_for_handles_or_archive(
                [handle],
                self._archive_dir,
                self._timeouts.node_startup,
                protocol_version=self._paths.protocol_version,
            )

        self._active_handles.append(handle)
        return handle

    def recreate_standalone(
        self,
        handle: DockerNodeHandle,
        config: NodeConfig,
        wait_running: bool = True,
    ) -> DockerNodeHandle:
        """Recreate a standalone container with new config but same volume/network.

        Stops and removes the existing container, then starts a new one on
        the same network with the same ports. The named volume (if any)
        persists, so the node restarts against existing data.

        Used for restart-drift tests.
        """
        container_name = handle.name
        network_name = handle.network_name
        ports = handle.ports

        # Establish the continuing file-log source while exec is available;
        # the replacement can exit before its first log read.
        handle.logs()
        handle.stop()
        # Snapshot the stopped container's logs before _ensure_no_container
        # removes it. The new container reuses the same name, so its
        # destroy_standalone archive would write to the same dest path —
        # use a `.pre-recreate.log` suffix to keep both runs distinct.
        handle.archive_log(self._archive_dir / f"{container_name}.pre-recreate.log")
        original_snapshot = RetiredLogSnapshot(name=container_name, log_text=handle.logs())
        self._retired_log_snapshots.append(original_snapshot)
        if handle in self._active_handles:
            self._active_handles.remove(handle)
        _ensure_no_container(container_name)
        _ensure_network(network_name)

        extra_cli: List[str] = []
        for flag in sorted(config.cli_flags):
            extra_cli.append(flag)
        for k, v in sorted(config.cli_options.items()):
            extra_cli.append(f"{k}={v}" if v else k)

        image = resolve_node_image()

        volume_name = handle.volume_name
        volume_arg = f"{volume_name}:/var/lib/rnode" if volume_name else "/var/lib/rnode"

        run_args = [
            "run",
            "-d",
            "--rm=false",
            "--user",
            "root",
            *_NODE_PORT_RESERVATION_ARGS,
            *_NODE_LOG_OPTS,
            "--name",
            container_name,
            "--network",
            network_name,
            "--network-alias",
            container_name,
            "-v",
            volume_arg,
            *self._signing_record_args(volume_name),
            "-v",
            f"{self._paths.standalone_conf}:/var/lib/rnode/rnode.conf:ro",
            "-v",
            f"{self._paths.standalone_wallets}:/var/lib/rnode/genesis/wallets.txt:ro",
            "-v",
            f"{self._paths.standalone_bonds}:/var/lib/rnode/genesis/bonds.txt:ro",
            "-p",
            f"{ports.protocol}:40400",
            "-p",
            f"{ports.grpc_ext}:40401",
            "-p",
            f"{ports.grpc_int}:40402",
            "-p",
            f"{ports.http}:40403",
            "-p",
            f"{ports.discovery}:40404",
            "-p",
            f"{ports.admin}:40405",
            image,
            *NODE_LOG_SINK_ARGS,
            "run",
            "-s",
            f"--host={container_name}",
            f"--validator-private-key={_BOOTSTRAP_PRIVATE_KEY}",
            "--allow-private-addresses",
            *extra_cli,
        ]

        result = _docker_run(run_args)
        if result.returncode != 0:
            raise RuntimeError(f"docker run (recreate) failed: {result.stderr}")

        new_handle = DockerNodeHandle(
            name=container_name,
            ports=ports,
            network=network_name,
            role=NodeRole.STANDALONE,
            volume_name=volume_name,
        )
        # The data volume and file-log prefix survive container recreation.
        new_handle._file_logs_seen = handle._file_logs_seen
        self._active_handles.append(new_handle)
        # The replacement owns the continuing file stream after handoff.
        # Until then, failures must leave the original evidence scannable.
        self._retired_log_snapshots[:] = [
            snapshot
            for snapshot in self._retired_log_snapshots
            if snapshot is not original_snapshot
        ]

        if wait_running:
            wait_for_handles_or_archive(
                [new_handle],
                self._archive_dir,
                self._timeouts.node_startup,
                protocol_version=self._paths.protocol_version,
            )

        return new_handle

    def destroy_standalone(self, handle: DockerNodeHandle) -> None:
        # A failed recreation can leave the caller holding the original
        # handle, while Docker operations by name address the replacement.
        for active in self._active_handles:
            if active.name == handle.name:
                handle = active
                self._active_handles.remove(handle)
                read_error = None
                try:
                    snapshot_text = handle.logs()
                except Exception as exc:
                    snapshot_text = ""
                    read_error = str(exc)
                self._retired_log_snapshots.append(
                    RetiredLogSnapshot(
                        name=handle.name, log_text=snapshot_text, read_error=read_error
                    )
                )
                break
        if self.keep_running:
            logger.info("Standalone %s kept running (--keep-running)", handle.name)
            return

        archive_handles([handle], self._archive_dir)

        try:
            handle.remove()
            suffix = handle.name.split("standalone")[-1] if "standalone" in handle.name else ""
            vol = f"test-{self._session_id}-standalone{suffix}-data"
            _docker("volume", "rm", "-f", vol, _signing_volume_for(vol))
            _docker("network", "rm", handle.network_name)
        finally:
            self._ports.release(handle.ports)

    # ── Joiner / observer lifecycle ─────────────────────────────────

    def add_node(
        self,
        shard_network: str,
        node_config: NodeConfig,
        bootstrap_handle: DockerNodeHandle,
        wait_running: bool = True,
        signing_record_of: Optional[DockerNodeHandle] = None,
    ) -> DockerNodeHandle:
        """Add a joiner or observer node to an existing shard.

        Role is taken from ``node_config.role``. JOINER attaches with
        validator identity (proposes); READONLY attaches without
        identity and with ``--heartbeat-disabled`` (sync-only).

        Args:
            wait_running: If True (default), wait for the node to reach
                Running state. Set False for tests expecting startup failure
                (e.g. token metadata mismatch).
            signing_record_of: A node whose signing record the joiner starts
                from, as a copy.
        """
        role = node_config.role
        if role == NodeRole.JOINER:
            self._joiner_counter = getattr(self, "_joiner_counter", 0) + 1
            role_key = f"joiner{self._joiner_counter}"
        elif role == NodeRole.READONLY:
            self._observer_counter = getattr(self, "_observer_counter", 0) + 1
            role_key = f"observer{self._observer_counter}"
        else:
            raise ValueError(f"add_node only supports JOINER or READONLY, got {role}")

        ports = self._ports.allocate()
        identity = node_config.identity
        # Join the shard's own namespace: the scope embedded in its network
        # name, so a joiner's DNS name and volume can never collide with a
        # later shard's roster.
        scope = shard_network.removeprefix("f1r3fly-test-")
        node_name = f"rnode.test.{scope}.{role_key}"
        volume_name = f"test-{scope}-{role_key}-data"

        bootstrap_url = (
            f"rnode://{BOOTSTRAP_NODE_ID}@{bootstrap_handle.name}?protocol=40400&discovery=40404"
        )

        image = resolve_node_image()

        extra_cli: List[str] = []
        for flag in sorted(node_config.cli_flags):
            extra_cli.append(flag)
        for k, v in sorted(node_config.cli_options.items()):
            extra_cli.append(f"{k}={v}" if v else k)

        cmd: List[str] = [
            "run",
            f"--host={node_name}",
            f"--bootstrap={bootstrap_url}",
            "--allow-private-addresses",
        ]
        if role == NodeRole.READONLY:
            cmd.append("--heartbeat-disabled")
        if identity:
            cmd.extend(
                [
                    f"--validator-public-key={identity.public_hex}",
                    f"--validator-private-key={identity.private_hex}",
                ]
            )
        cmd.extend(extra_cli)

        run_args = [
            "run",
            "-d",
            "--rm=false",
            "--user",
            "root",
            *_NODE_PORT_RESERVATION_ARGS,
            *_NODE_LOG_OPTS,
            "--name",
            node_name,
            "--network",
            shard_network,
            "--network-alias",
            node_name,
            "-v",
            f"{volume_name}:/var/lib/rnode",
            *(self._signing_record_args(volume_name) if identity else []),
            *(
                arg
                for name, value in genesis_pin_env(bootstrap_handle).items()
                for arg in ("-e", f"{name}={value}")
            ),
            "-v",
            f"{self._paths.rust_conf}:/var/lib/rnode/rnode.conf:ro",
            "-p",
            f"{ports.protocol}:40400",
            "-p",
            f"{ports.grpc_ext}:40401",
            "-p",
            f"{ports.grpc_int}:40402",
            "-p",
            f"{ports.http}:40403",
            "-p",
            f"{ports.discovery}:40404",
            "-p",
            f"{ports.admin}:40405",
            image,
            *NODE_LOG_SINK_ARGS,
            *cmd,
        ]

        if (
            getattr(bootstrap_handle, "fresh_shard_signers", None)
            and volume_name in _docker("volume", "ls", "-q", check=True).stdout.splitlines()
        ):
            raise RuntimeError("First-use requires a fresh joiner volume")
        _docker("volume", "create", volume_name)
        self._registry.register_volume(volume_name)
        if identity:
            self._create_signing_volume(volume_name)
            if signing_record_of is not None:
                self._copy_signing_record(signing_record_of, volume_name, image)

        _ensure_no_container(node_name)
        _ensure_network(shard_network)
        result = _docker_run(run_args)
        if result.returncode != 0:
            raise RuntimeError(f"docker run ({role_key}) failed: {result.stderr}")

        self._registry.register_container(node_name)

        handle = DockerNodeHandle(
            name=node_name,
            ports=ports,
            network=shard_network,
            role=role,
            identity=identity,
            volume_name=volume_name,
        )

        self._active_handles.append(handle)
        signers = getattr(bootstrap_handle, "fresh_shard_signers", None)
        if signers is not None:
            signers.register(handle)

        if wait_running:
            wait_for_handles_or_archive(
                [handle],
                self._archive_dir,
                self._timeouts.node_startup,
                protocol_version=self._paths.protocol_version,
            )
            confirm_fresh_validators(bootstrap_handle, [handle])
        return handle

    def remove_node(self, handle: DockerNodeHandle) -> None:
        if handle in self._active_handles:
            self._active_handles.remove(handle)
        # Snapshot the node's logs before any teardown that would
        # destroy its container/volume, so the autouse log scanner
        # still sees whatever the transient node emitted before its
        # handle was detached.
        read_error = None
        try:
            snapshot_text = handle.logs()
        except Exception as exc:
            snapshot_text = ""
            read_error = str(exc)
        self._retired_log_snapshots.append(
            RetiredLogSnapshot(name=handle.name, log_text=snapshot_text, read_error=read_error)
        )
        if self.keep_running:
            logger.info("Node %s kept running (--keep-running)", handle.name)
            return

        archive_handles([handle], self._archive_dir)

        try:
            handle.remove()
            if handle.volume_name:
                _docker("volume", "rm", "-f", handle.volume_name)
        finally:
            self._ports.release(handle.ports)

    # ── Global cleanup ──────────────────────────────────────────────

    def cleanup_all(self) -> None:
        self._registry.cleanup_all()

    @classmethod
    def force_cleanup_all_test_resources(cls) -> None:
        """Delegate to the Docker-specific aggressive cleanup helper.

        Keeps the shell-out-to-``docker`` logic in one place
        (:py:class:`DockerCleanupRegistry`) while exposing a provider-neutral
        entry point for ``shardctl test-reset``.
        """
        DockerCleanupRegistry.force_cleanup_all_test_resources()

    @classmethod
    def cleanup_session(cls, session_id: str) -> None:
        """Delegate to the registry's session-scoped cleanup."""
        DockerCleanupRegistry.cleanup_session(session_id)

    # ── Session adoption (--skip-setup --session-id) ────────────────

    def adopt_session(self, session_id: str) -> List[DockerNodeHandle]:
        """Find and wrap containers from a previous session.

        Adopts the running containers of one shard of the session — names
        ``rnode.test.<session_id>-s<n>.*`` (or a standalone's
        ``rnode.test.<session_id>.*``) — and returns them in canonical role
        order (bootstrap, validator1..N, readonly). ``session_id`` may be a
        shard scope (``<session_id>-s<n>``); it must be when the session
        has more than one running shard.
        """
        container_re = session_patterns(session_id).container
        # Only adopt running containers — stopped ones can't serve requests.
        result = _docker(
            "ps", "--filter", f"name=rnode.test.{session_id}", "--format", "{{.Names}}"
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"docker ps failed while adopting session {session_id!r}: {result.stderr.strip()}"
            )
        by_scope: Dict[str, List[str]] = {}
        for name in (result.stdout or "").strip().splitlines():
            match = container_re.match(name)
            if match:
                by_scope.setdefault(match.group("scope"), []).append(name)
        if not by_scope:
            raise ValueError(
                f"no running containers found for session_id={session_id!r}. "
                f"Expected names matching {container_re.pattern} (was the session torn down?)"
            )
        if len(by_scope) > 1:
            raise ValueError(
                f"session_id={session_id!r} has {len(by_scope)} running shards "
                f"({', '.join(sorted(by_scope))}); pass one of them as --session-id"
            )
        (names,) = by_scope.values()

        # Bootstrap first, then validators by number, then readonly. Deploy
        # queues are not nodes: a validator behind one takes its client ports
        # from the queue.
        def _sort_key(name: str) -> tuple:
            suffix = name.rsplit(".", 1)[-1]
            if suffix == "boot":
                return (0, 0)
            if suffix.startswith("validator"):
                try:
                    return (1, int(suffix[len("validator") :]))
                except ValueError:
                    return (1, 0)
            if suffix == "readonly":
                return (2, 0)
            return (3, 0)

        queues = {n for n in names if n.rsplit(".", 1)[-1].startswith(DEPLOY_QUEUE_PREFIX)}
        nodes = sorted((n for n in names if n not in queues), key=_sort_key)

        def _queue_for(name: str) -> Optional[str]:
            scope, suffix = name.rsplit(".", 1)
            slot = suffix[len("validator") :]
            if not suffix.startswith("validator") or not slot.isdigit():
                return None
            queue = f"{scope}.{deploy_queue_key(int(slot))}"
            return queue if queue in queues else None

        handles = [
            DockerNodeHandle.from_container(n, client_container=_queue_for(n)) for n in nodes
        ]
        self._active_handles.extend(handles)
        logger.info(
            "Adopted shard for session %s: %d nodes (%s)",
            session_id,
            len(handles),
            ", ".join(h.name.rsplit(".", 1)[-1] for h in handles),
        )
        return handles
