"""The Casper protocol version a test session runs its nodes at.

The base node configs (``conf/rust.conf`` and ``conf/standalone-dev.conf``)
pin ``casper.genesis-block-data.protocol-version``. A session that selects
another version runs its nodes from per-session copies of those files with
that setting changed, so the committed files stay the single source of every
other setting. A protocol 7 copy also sets
``casper.genesis-block-data.allow-pending-protocol = true``: a node whose
protocol 7 activation is Pending refuses a protocol 7 genesis without it, and
other nodes ignore it.

Each node's reported version is checked when it starts. A node that reports
another version fails the test: a wrong image must never pass, or be skipped,
as if it ran the selected protocol.
"""

from __future__ import annotations

import atexit
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import Dict, Optional, Sequence, Set

# This module loads no gRPC code at import time: the conftest disables
# gRPC fork support before gRPC loads, and config.py imports this module.
# The client is imported where a node is called.

# Environment default for ``--protocol-version``, for CI jobs.
PROTOCOL_VERSION_ENV = "F1R3FLY_PROTOCOL_VERSION"

_SETTING = re.compile(r"^(\s*protocol-version\s*=\s*)(\d+)\s*$", re.MULTILINE)

PENDING_PROTOCOL_VERSION = 7

PROTOCOL_VERSION_PATH = "casper.genesis-block-data.protocol-version"

OPT_IN_PATH = "casper.genesis-block-data.allow-pending-protocol"

ACTIVATION_WARNING = "awaits FIP approval"

_ACTIVATION_WARNINGS: Dict[str, Set[Optional[bool]]] = {}

_MISSING = object()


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


def _resolved(conf_text: str, path: str, source: str):
    """The value HOCON gives ``path`` in ``conf_text``, or ``_MISSING``.

    A relative ``include`` is read from the directory of ``source``, as the
    node reads it from the directory of the config file.

    The node merges its built-in defaults before it resolves substitutions,
    so a substitution elsewhere in the file can refer to a default that this
    file does not have. The file is therefore read without resolving them.
    A value at ``path`` that is itself a substitution is refused: only the
    node can resolve it."""
    from pyhocon import ConfigFactory
    from pyhocon.config_tree import ConfigSubstitution, ConfigValues

    basedir = os.path.dirname(source) or None
    try:
        value = ConfigFactory.parse_string(conf_text, basedir=basedir, resolve=False).get(
            path, _MISSING
        )
    except Exception as error:
        raise ValueError(f"{source} is not valid HOCON: {error}") from None
    if isinstance(value, (ConfigValues, ConfigSubstitution)):
        raise ValueError(f"{source} sets {path} with a substitution; set a literal value")
    return value


def with_pending_protocol_opt_in(conf_text: str, source: str) -> str:
    """``conf_text`` with ``allow-pending-protocol = true`` on the line after
    its ``protocol-version``. A file whose ``OPT_IN_PATH`` already resolves to
    ``true`` is returned unchanged. The result must resolve ``OPT_IN_PATH`` to
    ``true``."""
    configured_protocol_version(conf_text, source)
    current = _resolved(conf_text, OPT_IN_PATH, source)
    if current is True:
        text = conf_text
    elif current is _MISSING:
        match = _SETTING.search(conf_text)
        line_start = conf_text.rfind("\n", 0, match.end()) + 1
        line = conf_text[line_start : match.end()]
        indent = line[: len(line) - len(line.lstrip(" \t"))]
        text = (
            f"{conf_text[: match.end()]}\n{indent}allow-pending-protocol = true"
            f"{conf_text[match.end() :]}"
        )
    else:
        raise ValueError(
            f"{source} sets {OPT_IN_PATH} to {current!r}; a protocol "
            f"{PENDING_PROTOCOL_VERSION} session needs true"
        )
    if _resolved(text, OPT_IN_PATH, source) is not True:
        raise ValueError(f"The session copy of {source} does not resolve {OPT_IN_PATH} to true")
    return text


def session_conf_text(conf_text: str, version: int, source: str) -> str:
    """The per-session copy of ``conf_text`` for protocol ``version``. The
    copy must resolve ``PROTOCOL_VERSION_PATH`` to ``version``."""
    text = with_protocol_version(conf_text, version, source)
    if version == PENDING_PROTOCOL_VERSION:
        text = with_pending_protocol_opt_in(text, source)
    resolved = _resolved(text, PROTOCOL_VERSION_PATH, source)
    if resolved != version:
        raise ValueError(
            f"The session copy of {source} resolves {PROTOCOL_VERSION_PATH} to "
            f"{None if resolved is _MISSING else resolved!r}, not {version}"
        )
    return text


_INCLUDE = re.compile(r'^\s*include\s+(?:required\(\s*)?(?:file\(\s*)?"([^"]+)"', re.MULTILINE)


def _relative_includes(conf_text: str) -> list:
    """The file includes in ``conf_text`` that use a relative path."""
    return [
        target
        for target in _INCLUDE.findall(conf_text)
        if not os.path.isabs(target) and "://" not in target
    ]


def protocol_conf_copies(paths: Sequence[str], version: int, directory: Optional[str] = None):
    """Copies of the config files at ``paths`` for protocol ``version`` (see
    ``session_conf_text``), written to ``directory`` (a new temporary directory by
    default). Returns the copies' paths in the order of ``paths``."""
    if directory is None:
        directory = tempfile.mkdtemp(prefix=f"f1r3fly-protocol-{version}-")
        atexit.register(shutil.rmtree, directory, ignore_errors=True)
    copies = []
    for path in paths:
        with open(path, encoding="utf-8") as source:
            text = source.read()
        relative = _relative_includes(text)
        if relative:
            raise ValueError(
                f"{path} includes {relative} by a relative path; the protocol {version} "
                f"copy is written to another directory, so use an absolute include path"
            )
        copy = os.path.join(directory, os.path.basename(path))
        with open(copy, "w", encoding="utf-8") as target:
            target.write(session_conf_text(text, version, path))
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


def activation_warnings(handles) -> dict:
    """For each node in ``handles``, whether its log has the protocol
    activation warning ("awaits FIP approval"), or ``None`` if its log cannot
    be read. A missing warning is data, not a failure."""
    found = {}
    for handle in handles:
        try:
            found[handle.name] = ACTIVATION_WARNING in handle.logs()
        except (OSError, RuntimeError, subprocess.SubprocessError):
            found[handle.name] = None
    return found


def record_activation_warnings(handles, version: int) -> None:
    """Record ``activation_warnings`` for a protocol 7 session's nodes, for
    the session summary. Each start of a node name adds one result."""
    if version != PENDING_PROTOCOL_VERSION:
        return
    for name, logged in activation_warnings(handles).items():
        _ACTIVATION_WARNINGS.setdefault(name, set()).add(logged)


def activation_warning_summary() -> Optional[str]:
    """One line on which nodes logged the activation warning, or ``None`` if
    no protocol 7 node started in this process. A node counts as logged if
    any of its starts logged the warning."""
    if not _ACTIVATION_WARNINGS:
        return None
    logged = sorted(name for name, seen in _ACTIVATION_WARNINGS.items() if True in seen)
    absent = sorted(
        name for name, seen in _ACTIVATION_WARNINGS.items() if False in seen and True not in seen
    )
    unread = sorted(
        name for name, seen in _ACTIVATION_WARNINGS.items() if None in seen and True not in seen
    )
    parts = []
    if logged:
        parts.append(f"logged by {', '.join(logged)}")
    if absent:
        parts.append(f"not observed in {', '.join(absent)}")
    if unread:
        parts.append(f"log not readable for {', '.join(unread)}")
    return (
        f"protocol {PENDING_PROTOCOL_VERSION} activation warning ({ACTIVATION_WARNING!r}): "
        f"{'; '.join(parts)}"
    )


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
