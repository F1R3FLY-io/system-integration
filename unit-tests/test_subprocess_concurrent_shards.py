"""Two shards alive in one subprocess session do not share node state.

A module can hold more than one module-scoped shard, so a second shard starts
while the first still runs. Each shard's nodes need their own data directories
and names; otherwise the second shard's nodes start on the first shard's data.
"""

import dataclasses
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "integration-tests"))

from test.infra.config import ResourcePaths, ShardConfig, TimeoutConfig  # noqa: E402
from test.infra.keys import VALIDATOR1_ID, VALIDATOR2_ID  # noqa: E402
from test.infra.ports import PortAllocator  # noqa: E402
from test.infra.providers import subprocess as subprocess_mod  # noqa: E402
from test.infra.timeouts import TimeoutHierarchy  # noqa: E402

_BONDS = [(VALIDATOR1_ID, 100), (VALIDATOR2_ID, 100)]


class _ExitedProcess:
    pid = 0

    def __init__(self, cmd, **kwargs):
        self.args = cmd

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


def _provider(tmp_path, monkeypatch):
    binary = tmp_path / "node"
    binary.write_text("")
    binary.chmod(0o755)
    monkeypatch.setenv("F1R3FLY_NODE_BINARY", str(binary))
    monkeypatch.setattr(subprocess_mod.subprocess, "Popen", _ExitedProcess)
    paths = dataclasses.replace(ResourcePaths.resolve(), integration_tests=str(tmp_path))
    return subprocess_mod.SubprocessProvider(
        port_allocator=PortAllocator(base=46000, ceiling=46600),
        session_id="unit",
        keep_running=False,
        timeouts=TimeoutHierarchy(TimeoutConfig()),
        paths=paths,
    )


def _role(handle):
    return handle.name.split(".")[-1]


def test_two_live_shards_get_their_own_data_directories_and_names(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    first = provider.create_shard(ShardConfig(bonds=_BONDS), wait_running=False)
    second = provider.create_shard(ShardConfig(bonds=_BONDS), wait_running=False)

    assert not {h.data_dir for h in first} & {h.data_dir for h in second}
    assert not {h.name for h in first} & {h.name for h in second}
    assert [_role(h) for h in first] == [_role(h) for h in second]


def test_each_shard_node_keeps_its_signing_record_beside_its_own_data(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    first = provider.create_shard(ShardConfig(bonds=_BONDS), wait_running=False)
    second = provider.create_shard(ShardConfig(bonds=_BONDS), wait_running=False)

    records = {}
    for h in [*first, *second]:
        record = Path(h._spawn_env["SIGNING_RECORD_PATH"])
        assert record == subprocess_mod.signing_record_path(h.data_dir)
        records[h.name] = record
    assert len(set(records.values())) == len(records)

    validator = next(h for h in first if _role(h) == "validator1")
    record = records[validator.name]
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("signed")
    validator.wipe(keep_signing_record=False)
    assert not record.exists()


def test_destroying_one_live_shard_archives_it_and_leaves_the_other(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    first = provider.create_shard(ShardConfig(bonds=_BONDS), wait_running=False)
    second = provider.create_shard(ShardConfig(bonds=_BONDS), wait_running=False)
    for h in second:
        (h.data_dir / "marker").write_text(h.name)

    provider.destroy_shard(first)

    for h in second:
        assert (h.data_dir / "marker").read_text() == h.name
    archives = {log.parent for h in first for log in provider._archive_dir.glob(f"*/{h.name}.log")}
    assert len(archives) == 1
    (first_archive,) = archives
    assert not any((first_archive / f"{h.name}.log").exists() for h in second)


def test_a_kept_shard_is_adopted_with_its_own_data_directories_and_names(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    provider.create_shard(ShardConfig(bonds=_BONDS), wait_running=False)
    kept = provider.create_shard(ShardConfig(bonds=_BONDS), wait_running=False)
    live = {h.data_dir for h in kept}
    monkeypatch.setattr(
        subprocess_mod, "_find_pid_for_data_dir", lambda data_dir: 1 if data_dir in live else None
    )
    monkeypatch.setattr(
        subprocess_mod,
        "_process_cmdline",
        lambda pid: " ".join(
            [
                "node",
                "run",
                "--protocol-port=40400",
                "--api-port-grpc-external=40401",
                "--api-port-grpc-internal=40402",
                "--api-port-http=40403",
                "--discovery-port=40404",
                "--api-port-admin-http=40405",
            ]
        ),
    )

    adopted = _provider(tmp_path, monkeypatch).adopt_session("unit")

    assert {h.data_dir for h in adopted} == live
    assert {h.name for h in adopted} == {h.name for h in kept}
