"""The Casper protocol version a test session runs its nodes at.

The base node configs (``conf/rust.conf`` and ``conf/standalone-dev.conf``)
pin ``casper.genesis-block-data.protocol-version``. A session that selects
another version runs its nodes from per-session copies of those files with
only that setting changed, so the committed files stay the single source of
every other setting.

Each node's reported version is checked when it starts. A node that reports
another version fails the test: a wrong image must never pass, or be skipped,
as if it ran the selected protocol.
"""

from __future__ import annotations

import atexit
import os
import re
import shutil
import tempfile
import time
from typing import Optional, Sequence

# This module loads no gRPC code at import time: the conftest disables
# gRPC fork support before gRPC loads, and config.py imports this module.
# The client is imported where a node is called.

# Environment default for ``--protocol-version``, for CI jobs.
PROTOCOL_VERSION_ENV = "F1R3FLY_PROTOCOL_VERSION"

_SETTING = re.compile(r"^(\s*protocol-version\s*=\s*)(\d+)\s*$", re.MULTILINE)


class ProtocolVersionMismatchError(AssertionError):
    """A node runs a Casper protocol version other than the selected one."""


def parse_protocol_version(value: str, source: str) -> int:
    """A protocol version from an option or environment value."""
    try:
        version = int(value)
    except ValueError:
        raise ValueError(f"{source} must be a positive integer, got {value!r}") from None
    if version < 1:
        raise ValueError(f"{source} must be a positive integer, got {value!r}")
    return version


def configured_protocol_version(conf_text: str, source: str) -> int:
    """The ``protocol-version`` a node config file sets. The file must set it
    exactly once."""
    matches = _SETTING.findall(conf_text)
    if len(matches) != 1:
        raise ValueError(f"{source} must set protocol-version exactly once, found {len(matches)}")
    return int(matches[0][1])


def with_protocol_version(conf_text: str, version: int, source: str) -> str:
    """``conf_text`` with its ``protocol-version`` set to ``version``."""
    configured_protocol_version(conf_text, source)
    return _SETTING.sub(lambda match: f"{match.group(1)}{version}", conf_text)


def protocol_conf_copies(paths: Sequence[str], version: int, directory: Optional[str] = None):
    """Copies of the config files at ``paths`` with ``protocol-version`` set
    to ``version``, written to ``directory`` (a new temporary directory by
    default). Returns the copies' paths in the order of ``paths``."""
    if directory is None:
        directory = tempfile.mkdtemp(prefix=f"f1r3fly-protocol-{version}-")
        atexit.register(shutil.rmtree, directory, ignore_errors=True)
    copies = []
    for path in paths:
        with open(path, encoding="utf-8") as source:
            text = source.read()
        copy = os.path.join(directory, os.path.basename(path))
        with open(copy, "w", encoding="utf-8") as target:
            target.write(with_protocol_version(text, version, path))
        copies.append(copy)
    return copies


def reported_protocol_version(host: str, grpc_port: int) -> int:
    """The protocol version a running node reports. A node that does not
    report one (node ``dev``) runs protocol 1. Call this only after the node
    is ready: before its Casper instance starts, a node reports no version."""
    from f1r3fly.client import F1r3flyClient

    client = F1r3flyClient(host, grpc_port)
    try:
        return client.casper_protocol_version()
    finally:
        client.close()


def assert_protocol_version(handles, expected: int, grace: float = 10.0) -> None:
    """Every node in ``handles`` reports protocol ``expected``.

    A node that reports the SDK's default version (no version reported) while
    another is expected is read again for up to ``grace`` seconds, in case it
    answered before its Casper instance started."""
    from f1r3fly.client import DEFAULT_CASPER_PROTOCOL_VERSION

    wrong = {}
    for handle in handles:
        deadline = time.monotonic() + grace
        while True:
            reported = reported_protocol_version(handle.grpc_host, handle.ports.grpc_ext)
            if (
                reported == expected
                or reported != DEFAULT_CASPER_PROTOCOL_VERSION
                or time.monotonic() >= deadline
            ):
                break
            time.sleep(1.0)
        if reported != expected:
            wrong[handle.name] = reported
    if wrong:
        detail = ", ".join(f"{name} reports {version}" for name, version in sorted(wrong.items()))
        unreported = (
            f" A node that does not report a version counts as protocol "
            f"{DEFAULT_CASPER_PROTOCOL_VERSION}."
            if DEFAULT_CASPER_PROTOCOL_VERSION in wrong.values()
            else ""
        )
        raise ProtocolVersionMismatchError(
            f"The session runs protocol {expected}, but {detail}. The node build "
            f"does not support protocol {expected}, or ignores protocol-version.{unreported}"
        )
