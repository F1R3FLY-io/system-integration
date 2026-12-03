"""The subprocess provider keeps a shard's data directories on request.

A test that sees data for later analysis, such as a reissued slash, asks the
provider to keep the data of the next shard that it destroys. The nodes stop,
and each data directory moves next to the archived logs of that shard.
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


def _shard(provider):
    handles = provider.create_shard(ShardConfig(bonds=_BONDS), wait_running=False)
    for h in handles:
        (h.data_dir / "marker").write_text(h.name)
    return handles


def test_a_destroyed_shard_loses_its_data_by_default(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    handles = _shard(provider)
    provider.destroy_shard(handles)
    assert not any(h.data_dir.exists() for h in handles)
    assert not list(provider._archive_dir.glob("shard*/*-data"))


def test_the_next_shard_keeps_its_data_on_request(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    handles = _shard(provider)
    provider.keep_data_of_next_shard("reissue seen")
    provider.destroy_shard(handles)
    kept = {p.name: p for p in provider._archive_dir.glob("shard*/*-data")}
    assert set(kept) == {f"{h.name}-data" for h in handles}
    for h in handles:
        assert (kept[f"{h.name}-data"] / "marker").read_text() == h.name
        assert not h.data_dir.exists()


def test_the_request_applies_to_one_shard_only(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    provider.keep_data_of_next_shard("reissue seen")
    provider.destroy_shard(_shard(provider))
    second = _shard(provider)
    provider.destroy_shard(second)
    assert not any(h.data_dir.exists() for h in second)
    assert len(list(provider._archive_dir.glob("shard*/*-data"))) == len(second)


def test_a_failed_move_does_not_stop_the_teardown(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    handles = _shard(provider)
    failing = handles[0].name
    move = subprocess_mod.shutil.move

    def flaky_move(src, dst):
        if Path(dst).name == f"{failing}-data":
            raise OSError("disk full")
        return move(src, dst)

    monkeypatch.setattr(subprocess_mod.shutil, "move", flaky_move)
    provider.keep_data_of_next_shard("reissue seen")
    provider.destroy_shard(handles)
    kept = {p.name for p in provider._archive_dir.glob("shard*/*-data")}
    assert kept == {f"{h.name}-data" for h in handles[1:]}
    assert handles[0].data_dir.exists()
    assert provider.active_handles == []
