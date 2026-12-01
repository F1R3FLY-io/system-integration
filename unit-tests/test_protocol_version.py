"""Unit coverage for the session's Casper protocol version: per-session node
configs, the startup check and selection by the protocol_version marker."""

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "integration-tests"))

from test.infra import protocol  # noqa: E402
from test.infra.config import ResourcePaths  # noqa: E402

_CONF = """casper {
  genesis-block-data {
    protocol-version = 1
    number-of-active-validators = 10000
  }
}
"""


def test_base_configs_set_one_protocol_version():
    for name in ("rust.conf", "standalone-dev.conf"):
        text = (REPO_ROOT / "conf" / name).read_text()
        assert protocol.configured_protocol_version(text, name) == 1


def test_with_protocol_version_changes_only_that_setting():
    changed = protocol.with_protocol_version(_CONF, 7, "rust.conf")
    assert protocol.configured_protocol_version(changed, "copy") == 7
    assert changed == _CONF.replace("protocol-version = 1", "protocol-version = 7")


@pytest.mark.parametrize("text", ["casper {}\n", _CONF + "protocol-version = 2\n"])
def test_a_config_must_set_protocol_version_exactly_once(text):
    with pytest.raises(ValueError, match="exactly once"):
        protocol.configured_protocol_version(text, "rust.conf")


@pytest.mark.parametrize("value", ["0", "-1", "seven", ""])
def test_protocol_version_must_be_a_positive_integer(value):
    with pytest.raises(ValueError, match="positive integer"):
        protocol.parse_protocol_version(value, "--protocol-version")


def test_resource_paths_use_the_base_configs_at_their_version():
    paths = ResourcePaths.resolve()
    assert paths.protocol_version == 1
    assert paths.rust_conf == str(REPO_ROOT / "conf" / "rust.conf")
    assert ResourcePaths.resolve(1) == paths


def test_resource_paths_copy_the_configs_for_another_version():
    base = ResourcePaths.resolve()
    paths = ResourcePaths.resolve(7)
    assert paths.protocol_version == 7
    for copy, original in (
        (paths.rust_conf, base.rust_conf),
        (paths.standalone_conf, base.standalone_conf),
    ):
        assert copy != original
        text = Path(copy).read_text()
        assert protocol.configured_protocol_version(text, copy) == 7
        assert text == Path(original).read_text().replace(
            "protocol-version = 1", "protocol-version = 7"
        )


def _handle(name):
    return SimpleNamespace(name=name, grpc_host="127.0.0.1", ports=SimpleNamespace(grpc_ext=1))


def test_protocol_check_passes_when_every_node_reports_the_version(monkeypatch):
    monkeypatch.setattr(protocol, "reported_protocol_version", lambda host, port: 7)
    protocol.assert_protocol_version([_handle("boot"), _handle("validator1")], 7)


def test_protocol_check_names_every_node_on_another_version(monkeypatch):
    reported = {"boot": 7, "validator1": 1}
    handles = [_handle("boot"), _handle("validator1")]
    by_port = iter(reported[h.name] for h in handles)
    monkeypatch.setattr(protocol, "reported_protocol_version", lambda host, port: next(by_port))
    with pytest.raises(protocol.ProtocolVersionMismatchError) as error:
        protocol.assert_protocol_version(handles, 7)
    message = str(error.value)
    assert "validator1 reports 1" in message
    assert "boot" not in message
    assert "does not report a version counts as protocol 1" in message


def _conftest():
    return importlib.import_module("test.conftest")


class _Config:
    def __init__(self, conftest, version):
        self.stash = {conftest._PROTOCOL_VERSION: version, conftest._NODE_CAPABILITIES: frozenset()}
        self.deselected = []
        self.hook = SimpleNamespace(pytest_deselected=lambda items: self.deselected.extend(items))

    @staticmethod
    def getoption(name):
        return {"--provider": "subprocess", "--run-all-node-capability-tests": False}[name]


class _Item:
    def __init__(self, nodeid, *versions, marked=None):
        self.nodeid = nodeid
        marked = bool(versions) if marked is None else marked
        self._markers = [pytest.mark.protocol_version(*versions).mark] if marked else []

    def iter_markers(self, name):
        return iter(self._markers if name == "protocol_version" else ())

    def add_marker(self, marker):
        raise AssertionError(f"{self.nodeid} was marked {marker.name}; it must be deselected")


@pytest.mark.parametrize(
    ("version", "kept"),
    [(1, ["unmarked", "both"]), (7, ["protocol7", "both"])],
)
def test_tests_for_another_protocol_are_deselected_not_skipped(version, kept):
    conftest = _conftest()
    items = [_Item("unmarked"), _Item("protocol7", 7), _Item("both", 1, 7)]
    config = _Config(conftest, version)
    conftest.pytest_collection_modifyitems(config, items)
    assert [item.nodeid for item in items] == kept
    assert sorted(item.nodeid for item in config.deselected) == sorted(
        {"unmarked", "protocol7", "both"} - set(kept)
    )


def test_protocol_version_marker_takes_positive_integers():
    conftest = _conftest()
    for bad in ((), ("7",), (0,), (True,)):
        with pytest.raises(pytest.UsageError):
            conftest.pytest_collection_modifyitems(
                _Config(conftest, 1), [_Item("bad", *bad, marked=True)]
            )


def test_protocol_7_suite_lists_existing_test_roots():
    suite = (REPO_ROOT / "integration-tests/test/protocol-7-suite.txt").read_text().splitlines()
    assert suite
    for root in suite:
        path = REPO_ROOT / root
        assert path.is_dir() and any(path.glob("test_*.py")), root
