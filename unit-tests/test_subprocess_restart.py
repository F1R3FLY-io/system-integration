"""Subprocess restarts must reuse the node's own ports without stealing a listener."""

import errno
import socket
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration-tests"))

from test.infra import ports  # noqa: E402
from test.infra.providers import subprocess as provider  # noqa: E402
from test.infra.types import NodeRole, PortMapping  # noqa: E402


@pytest.fixture(params=["127.0.0.1", "0.0.0.0"])
def listener(request):
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((request.param, 0))
        sock.listen()
        yield sock


@pytest.fixture
def stopped_node(tmp_path, listener, monkeypatch):
    port = listener.getsockname()[1]
    data = tmp_path / "validator3"
    data.mkdir()
    (data / "marker").write_text("chain")
    record = provider.signing_record_path(data)
    record.parent.mkdir()
    record.write_text("sequence")
    proc = Mock()
    proc.poll.return_value = 0
    node = provider.SubprocessNodeHandle(
        name="validator3",
        ports=PortMapping.from_base(port),
        role=NodeRole.VALIDATOR,
        data_dir=data,
        log_path=tmp_path / "node.log",
        proc=proc,
        log_fh=None,
        spawn_args=["node", "--protocol-port", str(port), "--secret", "private-value"],
        spawn_env={"SECRET": "private-env"},
    )
    spawn = Mock()
    monkeypatch.setattr(provider, "subprocess", Mock(Popen=spawn))
    yield node, spawn
    if node._log_fh:
        node._log_fh.close()


def test_restart_reuses_time_wait_without_relaxing_allocation(stopped_node, listener, monkeypatch):
    node, spawn = stopped_node
    # Close the server end first so the old listener's port enters TIME_WAIT.
    with socket.create_connection(("127.0.0.1", node.ports.protocol), timeout=2) as client:
        connection, _ = listener.accept()
        connection.close()
        assert client.recv(1) == b""
    listener.close()
    assert not ports.PortAllocator._is_port_free(node.ports.protocol)
    monkeypatch.setattr(
        ports, "time", Mock(wraps=time, sleep=Mock(side_effect=AssertionError("waited")))
    )
    node.start()
    spawn.assert_called_once()
    assert spawn.call_args.args[0] == node._spawn_args
    assert spawn.call_args.kwargs["env"] == node._spawn_env
    assert (node.data_dir / "marker").read_text() == "chain"
    assert provider.signing_record_path(node.data_dir).read_text() == "sequence"


def test_restart_waits_for_delayed_release(stopped_node, listener, monkeypatch):
    node, spawn = stopped_node

    def release(_delay):
        spawn.assert_not_called()
        listener.close()

    clock = Mock()
    clock.monotonic.side_effect = [0.0, 0.0, 60.0]
    clock.sleep.side_effect = release
    monkeypatch.setattr(ports, "time", clock)
    node.start()
    clock.sleep.assert_called_once()
    spawn.assert_called_once()


def test_live_listener_blocks_spawn_and_reports_safe_context(stopped_node, monkeypatch):
    node, spawn = stopped_node
    clock = Mock()
    clock.monotonic.side_effect = [0.0, 59.9, 60.0]
    monkeypatch.setattr(ports, "time", clock)
    with pytest.raises(TimeoutError) as caught:
        node.start()
    clock.sleep.assert_called_once_with(pytest.approx(0.1))
    spawn.assert_not_called()
    message = str(caught.value)
    assert node.name in message and str(node.ports.protocol) in message
    assert "EADDRINUSE" in message and str(errno.EADDRINUSE) in message
    if sys.platform in ("linux", "darwin"):
        assert "LISTEN" in message
    assert "--secret" not in message and "private-" not in message


def test_unexpected_socket_error_fails_immediately(monkeypatch):
    denied = PermissionError(errno.EACCES, "Permission denied")
    monkeypatch.setattr(ports, "socket", Mock(socket=Mock(side_effect=denied)))
    with pytest.raises(PermissionError, match="validator3.*41548.*EACCES") as caught:
        ports.PortAllocator.wait_for_restart_ports("validator3", [41548])
    assert caught.value.__cause__ is denied


def test_restart_rechecks_earlier_ports_under_one_deadline(monkeypatch):
    # A competing listener claims the first port while the second is busy.
    clock = Mock()
    clock.monotonic.side_effect = [0.0, 0.8, 1.0]
    monkeypatch.setattr(ports, "time", clock)
    sockets = MagicMock()
    probe = sockets.socket.return_value.__enter__.return_value
    busy = OSError(errno.EADDRINUSE, "Address already in use")
    probe.listen.side_effect = [None, None, busy, busy]
    monkeypatch.setattr(ports, "socket", sockets)
    monkeypatch.setattr(ports, "_tcp_states", lambda port: "unavailable")

    with pytest.raises(TimeoutError, match="validator3.*41548.*EADDRINUSE.*unavailable"):
        ports.PortAllocator.wait_for_restart_ports("validator3", [41548, 41549], timeout=1)
    clock.sleep.assert_called_once_with(pytest.approx(0.2))
