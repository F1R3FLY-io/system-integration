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


@pytest.fixture(autouse=True)
def _no_recorded_activation_warnings(monkeypatch):
    monkeypatch.setattr(protocol, "_ACTIVATION_WARNINGS", {})


def _genesis_block_data(text):
    start = text.index("genesis-block-data {")
    return text[start : text.index("}", start)]


def test_a_protocol_1_copy_adds_no_pending_protocol_opt_in():
    assert protocol.session_conf_text(_CONF, 1, "rust.conf") == _CONF


def test_a_protocol_7_copy_sets_the_opt_in_once_inside_genesis_block_data():
    copy = protocol.session_conf_text(_CONF, 7, "rust.conf")
    assert protocol.configured_protocol_version(copy, "copy") == 7
    assert copy.count("allow-pending-protocol") == 1
    assert "    protocol-version = 7\n    allow-pending-protocol = true\n" in _genesis_block_data(
        copy
    )
    assert copy.replace("\n    allow-pending-protocol = true", "") == _CONF.replace(
        "protocol-version = 1", "protocol-version = 7"
    )


def test_a_protocol_7_copy_keeps_an_opt_in_the_file_already_sets():
    text = _CONF.replace(
        "    protocol-version = 1\n",
        "    protocol-version = 1\n    allow-pending-protocol = true\n",
    )
    copy = protocol.session_conf_text(text, 7, "rust.conf")
    assert copy.count("allow-pending-protocol") == 1
    assert copy == text.replace("protocol-version = 1", "protocol-version = 7")


@pytest.mark.parametrize("value", ["false", "yes"])
def test_a_protocol_7_copy_refuses_another_opt_in_value(value):
    text = _CONF.replace("  }\n}", f"    allow-pending-protocol = {value}\n  }}\n}}")
    with pytest.raises(ValueError, match=f"rust.conf sets allow-pending-protocol to {value}"):
        protocol.session_conf_text(text, 7, "rust.conf")


def test_a_protocol_7_copy_refuses_a_repeated_opt_in():
    text = _CONF.replace(
        "  }\n}", "    allow-pending-protocol = true\n    allow-pending-protocol = true\n  }\n}"
    )
    with pytest.raises(ValueError, match="exactly one allow-pending-protocol = true"):
        protocol.session_conf_text(text, 7, "rust.conf")


def _logging_handle(name, log):
    handle = _handle(name)
    handle.logs = lambda: log
    return handle


def test_the_activation_warning_is_recorded_only_for_protocol_7():
    boot = _logging_handle(
        "boot", "WARN casper.genesis-block-data.protocol-version: protocol 7 awaits FIP approval"
    )
    protocol.record_activation_warnings([boot], 1)
    assert protocol.activation_warning_summary() is None
    protocol.record_activation_warnings([boot, _logging_handle("validator1", "INFO ready")], 7)
    summary = protocol.activation_warning_summary()
    assert "logged by boot" in summary
    assert "validator1" not in summary


def test_a_missing_activation_warning_is_reported_not_failed():
    protocol.record_activation_warnings([_logging_handle("boot", "INFO ready")], 7)
    assert "not logged" in protocol.activation_warning_summary()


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
        assert text.count("allow-pending-protocol") == 1
        assert text.replace("\n    allow-pending-protocol = true", "") == Path(
            original
        ).read_text().replace("protocol-version = 1", "protocol-version = 7")


def test_base_configs_do_not_set_the_pending_protocol_opt_in():
    for name in ("rust.conf", "standalone-dev.conf"):
        assert "allow-pending-protocol" not in (REPO_ROOT / "conf" / name).read_text()


def _handle(name):
    return SimpleNamespace(name=name, grpc_host="127.0.0.1", ports=SimpleNamespace(grpc_ext=1))


def test_protocol_check_passes_when_every_node_reports_the_version(monkeypatch):
    monkeypatch.setattr(protocol, "reported_protocol_version", lambda host, port: 7)
    protocol.assert_protocol_version([_handle("boot"), _handle("validator1")], 7)


def test_protocol_check_names_every_node_on_another_version(monkeypatch):
    reported = {1: 7, 2: 1}
    monkeypatch.setattr(protocol, "reported_protocol_version", lambda host, port: reported[port])
    boot, v1 = _handle("boot"), _handle("validator1")
    boot.ports.grpc_ext, v1.ports.grpc_ext = 1, 2
    with pytest.raises(protocol.ProtocolVersionMismatchError) as error:
        protocol.assert_protocol_version([boot, v1], 7, grace=0)
    message = str(error.value)
    assert "validator1 reports 1" in message
    assert "boot" not in message
    assert "does not report a version counts as protocol 1" in message


def test_protocol_check_notes_unreported_versions_only_when_one_reads_as_default(monkeypatch):
    monkeypatch.setattr(protocol, "reported_protocol_version", lambda host, port: 3)
    with pytest.raises(protocol.ProtocolVersionMismatchError) as error:
        protocol.assert_protocol_version([_handle("boot")], 7, grace=0)
    assert "boot reports 3" in str(error.value)
    assert "does not report a version" not in str(error.value)


def test_protocol_check_reads_a_default_version_again_within_the_grace(monkeypatch):
    reads = iter([1, 1, 7])
    monkeypatch.setattr(protocol, "reported_protocol_version", lambda host, port: next(reads))
    monkeypatch.setattr(protocol.time, "sleep", lambda _seconds: None)
    protocol.assert_protocol_version([_handle("boot")], 7, grace=60)


def test_adopted_shard_is_checked_against_the_session_protocol(monkeypatch):
    from test.infra import shard as shard_mod

    checked = []
    monkeypatch.setattr(
        shard_mod, "assert_protocol_version", lambda handles, version: checked.append(version)
    )
    monkeypatch.setattr(shard_mod.Shard, "__init__", lambda self, **_kwargs: None)
    shard_mod.Shard.from_handles(None, [_handle("boot")], None, None, 7)
    assert checked == [7]


def _conftest():
    return importlib.import_module("test.conftest")


class _Config:
    def __init__(self, conftest, version):
        self.stash = {
            conftest._PROTOCOL_VERSION: version,
            conftest._BASE_PROTOCOL_VERSION: 1,
            conftest._NODE_CAPABILITIES: frozenset(),
        }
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


def test_unmarked_tests_follow_the_base_config_version():
    conftest = _conftest()
    items = [_Item("unmarked"), _Item("protocol1", 1)]
    config = _Config(conftest, 7)
    config.stash[conftest._BASE_PROTOCOL_VERSION] = 7
    conftest.pytest_collection_modifyitems(config, items)
    assert [item.nodeid for item in items] == ["unmarked"]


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
