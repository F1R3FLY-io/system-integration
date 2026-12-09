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
- ``logs/<node>.log``: each node's full log, at teardown.

A node that does not answer does not fail the test: its identity file holds
the error, and its metrics file for that label is not written.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Callable, Dict, Optional, Sequence

import requests

from .providers.base import archive_handles

logger = logging.getLogger(__name__)

ENV_DIR = "CAPACITY_EVIDENCE_DIR"
ENV_SETUP_ONLY = "CAPACITY_SETUP_ONLY"
SETTLE_SECONDS = 60.0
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
    (block,) = response.json()
    return block.get("blockInfo", block)["blockHash"]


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
        self.settle_seconds = settle_seconds
        self._sleep = sleep
        self._nodes: Sequence = ()
        self._lfb_start: Dict[str, Optional[int]] = {}

    @classmethod
    def from_env(cls) -> Optional["CapacityEvidence"]:
        root = os.environ.get(ENV_DIR, "").strip()
        return cls(Path(root)) if root else None

    def _write_json(self, relative: str, value) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")

    def ceremony_failed(self, error: BaseException) -> None:
        self._write_json(
            "ceremony.json",
            {"status": "failed", "genesis_hash": None, "error": f"{type(error).__name__}: {error}"},
        )

    def shard_ready(self, nodes: Sequence) -> None:
        """Write ``ceremony.json``, the identity files and the ``ready``
        metrics for the nodes of a shard that came up."""
        self._nodes = list(nodes)
        identities = [self._identity(node) for node in self._nodes]
        hashes = {i["genesis_hash"] for i in identities if i["genesis_hash"]}
        self._write_json(
            "ceremony.json",
            {
                "status": "completed",
                "genesis_hash": hashes.pop() if len(hashes) == 1 else None,
                "error": None
                if len(hashes) <= 1
                else f"the nodes report different genesis hashes: {sorted(hashes)}",
            },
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

    def metrics(self, label: str) -> None:
        for node in self._nodes:
            try:
                body = node.http_get("/metrics", timeout=_TIMEOUT).text
            except Exception as exc:
                logger.warning("evidence: no %s metrics from %s: %s", label, node.name, exc)
                continue
            path = self.root / "metrics" / label / f"{node.name}.prom"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)

    def on_event(self, event: str, phase: Optional[str] = None) -> None:
        """The ``on_event`` callback of ``run_load``."""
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
            self.metrics(f"{phase}-{event[len('step_') :]}")
        elif event == "drained":
            self.metrics("drained")

    def logs(self, handles: Sequence) -> None:
        archive_handles(handles, self.root / "logs")
