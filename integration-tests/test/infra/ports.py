"""Port allocation for the test framework.

Allocates non-overlapping 6-port blocks from the reserved range
(41000-42999). Each block maps to a single node's port layout:
protocol, gRPC-ext, gRPC-int, HTTP, discovery, admin-HTTP.

Thread-safe via ``threading.Lock`` for pytest-xdist compatibility.
Socket-verified: each allocation checks that the base port is
actually bindable before returning it.
"""

from __future__ import annotations

import errno
import logging
import socket
import subprocess
import sys
import threading
import time
from typing import List

from .types import PortMapping

logger = logging.getLogger(__name__)

_BASE = 41000
_CEILING = 49000
_BLOCK_SIZE = 6
_WORKER_RANGE = 500  # ports per xdist worker (83 nodes max per worker)


def _tcp_states(port: int) -> str:
    """Best-effort local TCP states only. Never include process details or peers."""
    states = set()
    if sys.platform == "darwin":
        try:
            output = subprocess.check_output(
                ["lsof", "-nP", f"-iTCP:{port}", "-FnT"],
                text=True,
                timeout=1,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            return "unavailable"
        # lsof also matches peer ports. Only keep state fields for local matches.
        local = False
        for line in output.splitlines():
            if line.startswith("n"):
                local = line.partition("->")[0].endswith(f":{port}")
            elif local and line.startswith("TST="):
                states.add(line[4:])
    else:
        # Linux /proc/net/tcp{,6} uses hexadecimal local ports and TCP state codes.
        names = {
            "01": "ESTABLISHED",
            "02": "SYN_SENT",
            "03": "SYN_RECV",
            "04": "FIN_WAIT1",
            "05": "FIN_WAIT2",
            "06": "TIME_WAIT",
            "07": "CLOSE",
            "08": "CLOSE_WAIT",
            "09": "LAST_ACK",
            "0A": "LISTEN",
            "0B": "CLOSING",
        }
        available = False
        for path in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                with open(path) as table:
                    for line in table:
                        fields = line.split()
                        if len(fields) >= 4 and fields[1].endswith(f":{port:04X}"):
                            states.add(names.get(fields[3], "unknown"))
                    available = True
            except OSError:
                continue
        if not available:
            return "unavailable"
    return ", ".join(sorted(states)) or "none observed"


class PortAllocator:
    """Session-scoped port allocator that prevents collisions.

    When running under pytest-xdist, each worker gets a non-overlapping
    port range based on its worker ID (gw0, gw1, ...). This prevents
    port collisions across parallel workers without inter-process
    coordination.
    """

    def __init__(self, base: int = _BASE, ceiling: int = _CEILING, worker_id: str = "") -> None:
        self._lock = threading.Lock()
        if worker_id and worker_id.startswith("gw"):
            worker_num = int(worker_id[2:])
            base = _BASE + (worker_num * _WORKER_RANGE)
            ceiling = base + _WORKER_RANGE
        self._base = base
        self._next = base
        self._ceiling = min(ceiling, _CEILING)
        # Blocks released by providers when their node is removed. Reused
        # (oldest first, still bind-probed) before consuming fresh range.
        # Without reuse the allocator is strictly monotonic and a long
        # single-worker session that creates/destroys many shards exhausts
        # its whole range while nearly every earlier block is free again
        # (soak preflight 31919610258: 14 errors + 2 failures at 46% of
        # the custom suite).
        self._released: List[int] = []
        # Blocks currently handed out and not yet released. Guards reuse:
        # a just-allocated block whose node has not bound its ports yet
        # must never be handed out a second time via the free-list.
        self._in_use: set = set()

    def allocate(self) -> PortMapping:
        """Allocate a 6-port block for a single node.

        Serves released blocks first (FIFO), then fresh range. Skips a
        block if any of its 6 ports is already bound (TIME_WAIT from a
        previous test, ephemeral assignment by another process, or a
        leftover container).

        Raises RuntimeError if the entire test range is exhausted.
        """
        with self._lock:
            # Released blocks: probe each once per call; blocks still in
            # TIME_WAIT go back to the end of the queue for a later call.
            requeue: List[int] = []
            reused = None
            while self._released:
                base = self._released.pop(0)
                if self._block_free(base) is None:
                    reused = base
                    break
                requeue.append(base)
            self._released.extend(requeue)
            if reused is not None:
                self._in_use.add(reused)
                return PortMapping.from_base(reused)

            while self._next + _BLOCK_SIZE <= self._ceiling:
                base = self._next
                self._next += _BLOCK_SIZE
                busy = self._block_free(base)
                if busy is None:
                    self._in_use.add(base)
                    return PortMapping.from_base(base)
                logger.debug(
                    "Block %d-%d skipped: port %d in use", base, base + _BLOCK_SIZE - 1, busy
                )
            raise RuntimeError(
                f"test port range exhausted ({self._base}-{self._ceiling}). "
                f"Too many concurrent nodes or leftover TIME_WAIT sockets."
            )

    def release(self, mapping: PortMapping) -> None:
        """Return a block to the allocator after its node is removed.

        Safe to call more than once for the same block (subsequent calls
        are no-ops), and ignores blocks this allocator never handed out
        (e.g. handles adopted from a pre-existing container).
        """
        base = mapping.protocol
        with self._lock:
            if base not in self._in_use:
                return
            self._in_use.discard(base)
            self._released.append(base)

    def allocate_many(self, count: int) -> List[PortMapping]:
        """Allocate ``count`` port blocks."""
        return [self.allocate() for _ in range(count)]

    @classmethod
    def _block_free(cls, base: int):
        """Return the first busy port in the block, or None if all free."""
        return next(
            (p for p in range(base, base + _BLOCK_SIZE) if not cls._is_port_free(p)),
            None,
        )

    @staticmethod
    def _is_port_free(port: int) -> bool:
        """Require a plain bind for fresh allocations shared across providers.

        Docker host-port publishing can reject ports in TIME_WAIT even
        when a subprocess listener can reuse them.
        """
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("0.0.0.0", port))
                return True
        except OSError:
            return False

    @staticmethod
    def wait_for_restart_ports(node: str, ports: List[int], timeout: float = 60.0) -> None:
        """Check all subprocess listeners in one pass under a single deadline."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                for port in ports:
                    # Rust checks loopback at startup and serves on the wildcard
                    # address. On macOS a wildcard bind alone can miss a live
                    # loopback listener. Match the Unix reuse setting of Tokio.
                    for host in ("127.0.0.1", "0.0.0.0"):
                        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                            probe.bind((host, port))
                            probe.listen(1)
                return
            except OSError as exc:
                code = errno.errorcode.get(exc.errno, "unknown")
                detail = f"{node} restart on {host}:{port} failed ({code}): {exc}"
                if exc.errno != errno.EADDRINUSE:
                    raise OSError(exc.errno, detail) from exc
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"{detail} after {timeout}s. TCP states: {_tcp_states(port)}"
                    ) from exc
                time.sleep(min(0.5, remaining))

    @staticmethod
    def wait_for_port_listening(host: str, port: int, timeout: float = 120.0) -> None:
        """Block until a TCP connection to ``host:port`` succeeds."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(2.0)
                    s.connect((host, port))
                    return
            except (OSError, ConnectionRefusedError):
                time.sleep(1.0)
        raise TimeoutError(f"{host}:{port} not listening after {timeout}s")
