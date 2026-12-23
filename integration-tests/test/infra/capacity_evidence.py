"""Evidence files of one ``test_capacity_ramp`` session.

Set ``CAPACITY_EVIDENCE_DIR`` to write them; when it is not set the test does
not change. The files, all in that directory:

- ``ceremony.json``: whether the shard came up, and its genesis hash.
- ``identity/<node>.json``: each node's ``/api/ready`` status, ``/api/status``
  body and genesis hash, once the shard is ready.
- ``metrics/<label>/<node>.prom``: each node's ``/metrics`` body, unchanged, at
  ``ready``, at ``<phase>-start`` and ``<phase>-end`` of each step, and at
  ``drained``.
- ``smoke.json``: whether the workload's setup deploys finished, and each
  node's finalized height before the setup and ``settle_seconds`` after it.
- ``logs/<node>.log``: each node's full log, at teardown. When the shard does
  not come up, ``logs/startup/`` holds the logs that the provider archived.

The directory must be empty or absent, so that a retry cannot leave files of
an earlier attempt. A node that does not answer does not fail the test: its
identity file holds the error, and its metrics file for that label is not
written. The nodes are scraped at the same time, with one deadline for each
label; the scrapes after ``ready`` do not wait, so they do not delay the
submissions or the convergence after the drain.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

import requests

from .providers.base import archive_handles

logger = logging.getLogger(__name__)

ENV_DIR = "CAPACITY_EVIDENCE_DIR"
ENV_SETUP_ONLY = "CAPACITY_SETUP_ONLY"
SETTLE_SECONDS = 60.0
METRICS_SECONDS = 10.0
_TIMEOUT = 30


def setup_only_from_env() -> bool:
    """``CAPACITY_SETUP_ONLY=1``: stop after the workload's setup. It writes
    only evidence, so it needs ``CAPACITY_EVIDENCE_DIR``."""
    setup_only = os.environ.get(ENV_SETUP_ONLY, "") == "1"
    if setup_only and not os.environ.get(ENV_DIR, "").strip():
        raise ValueError(f"{ENV_SETUP_ONLY}=1 needs {ENV_DIR}")
    return setup_only


def genesis_hash(node) -> str:
    """The block hash of ``node``'s block at height 0."""
    response = requests.get(f"{node.http_url}/api/blocks/0/0", timeout=_TIMEOUT)
    response.raise_for_status()
    for block in response.json():
        info = block.get("blockInfo", block)
        if info.get("blockNumber", 0) == 0:
            return info["blockHash"]
    raise ValueError("the node returned no block at height 0")


def _filesystem_now() -> float:
    """The current time as the filesystem stamps files. The kernel stamps them
    from a coarser clock than ``time.time()``, so a file written just after a
    ``time.time()`` reading can carry an earlier modification time."""
    with tempfile.TemporaryFile() as probe:
        return os.fstat(probe.fileno()).st_mtime


def _finalized_height(node) -> Optional[int]:
    try:
        return node.get_current_block_number()
    except Exception as exc:
        logger.warning("evidence: no finalized height from %s: %s", node.name, exc)
        return None


class CapacityEvidence:
    def __init__(
        self,
        root: Path,
        settle_seconds: float = SETTLE_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.root = Path(root)
        if self.root.exists() and any(self.root.iterdir()):
            raise ValueError(
                f"{ENV_DIR} {self.root} is not empty: use a new directory for each attempt"
            )
        self.settle_seconds = settle_seconds
        self.setup_failed = False
        self._sleep = sleep
        self._started = _filesystem_now()
        self._nodes: Sequence = ()
        self._lfb_start: Dict[str, Optional[int]] = {}
        self._scrapes = ThreadPoolExecutor(max_workers=8, thread_name_prefix="evidence-metrics")
        self._pending: List[Future] = []

    @classmethod
    def from_env(cls) -> Optional["CapacityEvidence"]:
        root = os.environ.get(ENV_DIR, "").strip()
        return cls(Path(root)) if root else None

    def _write_json(self, relative: str, value) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")

    def ceremony_failed(self, error: BaseException, provider=None) -> None:
        """Write ``ceremony.json`` for a shard that did not come up, and copy
        into ``logs/startup/`` the logs that ``provider`` archived since this
        session started."""
        self._write_json(
            "ceremony.json",
            {"status": "failed", "genesis_hash": None, "error": f"{type(error).__name__}: {error}"},
        )
        archive = getattr(provider, "_archive_dir", None)
        if archive is None or not Path(archive).is_dir():
            return
        for path in Path(archive).rglob("*"):
            if path.is_file() and path.stat().st_mtime >= self._started:
                target = self.root / "logs" / "startup" / path.relative_to(archive)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)

    def shard_ready(self, nodes: Sequence) -> None:
        """Write ``ceremony.json``, the identity files and the ``ready``
        metrics for the nodes of a shard that came up."""
        self._nodes = list(nodes)
        identities = [self._identity(node) for node in self._nodes]
        hashes = sorted({i["genesis_hash"] for i in identities if i["genesis_hash"]})
        if len(hashes) == 1:
            genesis, error = hashes[0], None
        elif hashes:
            genesis, error = None, f"the nodes report different genesis hashes: {hashes}"
        else:
            genesis, error = None, "no node reported a genesis hash"
        self._write_json(
            "ceremony.json", {"status": "completed", "genesis_hash": genesis, "error": error}
        )
        self.metrics("ready")

    def _identity(self, node) -> dict:
        identity: dict = {"node": node.name, "ready_status": None, "status": None}
        errors = []
        try:
            identity["ready_status"] = requests.get(
                f"{node.http_url}/api/ready", timeout=_TIMEOUT
            ).status_code
        except Exception as exc:
            errors.append(f"/api/ready: {exc}")
        try:
            identity["status"] = node.api_get("/status", timeout=_TIMEOUT)
        except Exception as exc:
            errors.append(f"/api/status: {exc}")
        try:
            identity["genesis_hash"] = genesis_hash(node)
        except Exception as exc:
            identity["genesis_hash"] = None
            errors.append(f"/api/blocks/0/0: {exc}")
        if errors:
            identity["errors"] = errors
        self._write_json(f"identity/{node.name}.json", identity)
        return identity

    def _scrape(self, node, label: str) -> None:
        try:
            body = node.http_get("/metrics", timeout=METRICS_SECONDS).text
        except Exception as exc:
            logger.warning("evidence: no %s metrics from %s: %s", label, node.name, exc)
            return
        path = self.root / "metrics" / label / f"{node.name}.prom"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)
        except OSError as exc:
            logger.warning("evidence: cannot write %s: %s", path, exc)

    def metrics(self, label: str, block: bool = True) -> None:
        """Scrape every node at the same time. With ``block``, wait at most
        ``METRICS_SECONDS`` for all of them; without it, return at once."""
        scrapes = [self._scrapes.submit(self._scrape, node, label) for node in self._nodes]
        if not block:
            self._pending.extend(scrapes)
            return
        _, late = wait(scrapes, timeout=METRICS_SECONDS)
        if late:
            logger.warning("evidence: %d %s scrapes did not finish in time", len(late), label)

    def on_event(self, event: str, phase: Optional[str] = None) -> None:
        """The ``on_event`` callback of ``run_load``. An error here is
        logged and does not stop the load."""
        if event == "prepare_failed":
            self.setup_failed = True
        try:
            self._on_event(event, phase)
        except Exception:
            logger.exception("evidence: %s %s not written", event, phase or "")

    def _on_event(self, event: str, phase: Optional[str]) -> None:
        if event == "before_prepare":
            self._lfb_start = {n.name: _finalized_height(n) for n in self._nodes}
        elif event in ("prepared", "prepare_failed"):
            if event == "prepared":
                self._sleep(self.settle_seconds)
            self._write_json(
                "smoke.json",
                {
                    "deploys_terminal": event == "prepared",
                    "lfb_start": self._lfb_start,
                    "lfb_end": {n.name: _finalized_height(n) for n in self._nodes},
                },
            )
        elif event in ("step_start", "step_end"):
            self.metrics(f"{phase}-{event[len('step_') :]}", block=False)
        elif event == "drained":
            self.metrics("drained", block=False)

    def logs(self, handles: Sequence) -> None:
        """Wait for the step scrapes that are still open, then archive the
        node logs."""
        wait(self._pending, timeout=METRICS_SECONDS)
        self._scrapes.shutdown(wait=False)
        archive_handles(handles, self.root / "logs")
