"""Evidence files of test_capacity_ramp (CAPACITY_EVIDENCE_DIR), and the
run_load events that write them, without a node."""

import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "integration-tests"))

evidence_mod = importlib.import_module("test.infra.capacity_evidence")
load_run = importlib.import_module("test.infra.load_run")

GENESIS = "ab" * 32


class FakeNode:
    def __init__(self, name, height=5, down=False, genesis=GENESIS):
        self.name = name
        self.http_url = f"http://{name}"
        self.height = height
        self.down = down
        self.genesis = genesis

    def _check(self):
        if self.down:
            raise ConnectionError(f"{self.name} is down")

    def api_get(self, path, timeout=60):
        self._check()
        assert path == "/status"
        return {"version": "test", "node": self.name}

    def http_get(self, path, timeout=60):
        self._check()
        assert path == "/metrics"
        return SimpleNamespace(text=f"# {self.name}\nblock_height {self.height}\n")

    def get_current_block_number(self):
        self._check()
        return self.height


@pytest.fixture
def nodes(monkeypatch):
    by_url = {}

    def fake_get(url, timeout):
        base, _, path = url.partition("/api/")
        node = by_url[base]
        node._check()
        if path == "ready":
            return SimpleNamespace(status_code=200)
        assert path == "blocks/0/0", path
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: [{"blockHash": node.genesis, "blockNumber": 0}],
        )

    monkeypatch.setattr(evidence_mod.requests, "get", fake_get)
    made = [FakeNode("validator1"), FakeNode("readonly")]
    for node in made:
        by_url[node.http_url] = node
    return made, by_url


def read(path):
    return json.loads(path.read_text())


def test_shard_ready_writes_ceremony_identities_and_ready_metrics(tmp_path, nodes):
    made, _ = nodes
    evidence = evidence_mod.CapacityEvidence(tmp_path)
    evidence.shard_ready(made)

    assert read(tmp_path / "ceremony.json") == {
        "status": "completed",
        "genesis_hash": GENESIS,
        "error": None,
    }
    identity = read(tmp_path / "identity" / "validator1.json")
    assert identity == {
        "node": "validator1",
        "ready_status": 200,
        "status": {"version": "test", "node": "validator1"},
        "genesis_hash": GENESIS,
    }
    prom = tmp_path / "metrics" / "ready" / "readonly.prom"
    assert prom.read_text() == "# readonly\nblock_height 5\n"


def test_a_node_that_does_not_answer_is_recorded_and_does_not_fail(tmp_path, nodes):
    made, by_url = nodes
    down = FakeNode("validator2", down=True)
    by_url[down.http_url] = down
    evidence = evidence_mod.CapacityEvidence(tmp_path)
    evidence.shard_ready([*made, down])

    identity = read(tmp_path / "identity" / "validator2.json")
    assert identity["ready_status"] is None and identity["genesis_hash"] is None
    assert len(identity["errors"]) == 3
    assert read(tmp_path / "ceremony.json")["genesis_hash"] == GENESIS
    assert not (tmp_path / "metrics" / "ready" / "validator2.prom").exists()
    assert (tmp_path / "metrics" / "ready" / "validator1.prom").exists()


def test_different_genesis_hashes_are_an_error_in_the_ceremony(tmp_path, nodes):
    made, by_url = nodes
    other = FakeNode("validator2", genesis="cd" * 32)
    by_url[other.http_url] = other
    evidence = evidence_mod.CapacityEvidence(tmp_path)
    evidence.shard_ready([*made, other])

    ceremony = read(tmp_path / "ceremony.json")
    assert ceremony["status"] == "completed" and ceremony["genesis_hash"] is None
    assert "different genesis hashes" in ceremony["error"]


def test_a_failed_ceremony_has_no_genesis_hash(tmp_path):
    evidence_mod.CapacityEvidence(tmp_path).ceremony_failed(TimeoutError("boot did not start"))
    assert read(tmp_path / "ceremony.json") == {
        "status": "failed",
        "genesis_hash": None,
        "error": "TimeoutError: boot did not start",
    }


def test_events_write_smoke_after_the_settle_wait_and_step_metrics(tmp_path, nodes):
    made, _ = nodes
    slept = []
    evidence = evidence_mod.CapacityEvidence(tmp_path, sleep=slept.append)
    evidence.shard_ready(made)

    evidence.on_event("before_prepare")
    for node in made:
        node.height = 9
    evidence.on_event("prepared")
    assert slept == [evidence_mod.SETTLE_SECONDS]
    assert read(tmp_path / "smoke.json") == {
        "deploys_terminal": True,
        "lfb_start": {"validator1": 5, "readonly": 5},
        "lfb_end": {"validator1": 9, "readonly": 9},
    }

    evidence.on_event("step_start", "mix@1")
    evidence.on_event("step_end", "mix@1")
    evidence.on_event("drained")
    labels = sorted(p.name for p in (tmp_path / "metrics").iterdir())
    assert labels == ["drained", "mix@1-end", "mix@1-start", "ready"]
    assert (tmp_path / "metrics" / "mix@1-end" / "validator1.prom").exists()


def test_a_failed_setup_writes_smoke_without_the_wait(tmp_path, nodes):
    made, _ = nodes
    slept = []
    evidence = evidence_mod.CapacityEvidence(tmp_path, sleep=slept.append)
    evidence.shard_ready(made)
    evidence.on_event("before_prepare")
    evidence.on_event("prepare_failed")

    assert slept == []
    assert read(tmp_path / "smoke.json")["deploys_terminal"] is False


def test_logs_are_archived_per_handle(tmp_path):
    written = []
    handles = [
        SimpleNamespace(name=n, archive_log=lambda path, n=n: written.append((n, path)))
        for n in ("boot", "validator1")
    ]
    evidence_mod.CapacityEvidence(tmp_path).logs(handles)
    assert written == [
        ("boot", tmp_path / "logs" / "boot.log"),
        ("validator1", tmp_path / "logs" / "validator1.log"),
    ]


def test_without_the_directory_there_is_no_evidence(monkeypatch):
    monkeypatch.delenv(evidence_mod.ENV_DIR, raising=False)
    monkeypatch.delenv(evidence_mod.ENV_SETUP_ONLY, raising=False)
    assert evidence_mod.CapacityEvidence.from_env() is None
    assert evidence_mod.setup_only_from_env() is False


def test_setup_only_needs_the_directory(monkeypatch, tmp_path):
    monkeypatch.delenv(evidence_mod.ENV_DIR, raising=False)
    monkeypatch.setenv(evidence_mod.ENV_SETUP_ONLY, "1")
    with pytest.raises(ValueError, match="needs CAPACITY_EVIDENCE_DIR"):
        evidence_mod.setup_only_from_env()
    monkeypatch.setenv(evidence_mod.ENV_DIR, str(tmp_path))
    assert evidence_mod.setup_only_from_env() is True
    assert evidence_mod.CapacityEvidence.from_env().root == tmp_path


class FakeWorkload:
    name = "fake"

    def __init__(self, error=None):
        self.error = error
        self.prepared = False

    def prepare(self, context):
        if self.error:
            raise self.error
        self.prepared = True


def setup_shard():
    validator = SimpleNamespace(name="validator1")
    readonly = SimpleNamespace(name="readonly")
    return SimpleNamespace(
        named_validators={"validator1": validator},
        readonly=readonly,
        all_nodes=[validator, readonly],
    )


def run_setup_only(monkeypatch, workload, events):
    monkeypatch.setattr(load_run, "VabnSource", lambda validators: object())
    result = load_run.run_load(
        setup_shard(),
        ["key"],
        workload,
        [load_run.Step("fake@1", 1.0, 1.0)],
        SimpleNamespace(finalization=1.0),
        resubmit=False,
        stop_on_failure=True,
        wait_for_baseline=False,
        on_event=lambda event, phase=None: events.append((event, phase)),
        setup_only=True,
    )
    return result


def test_run_load_setup_only_stops_after_the_setup(monkeypatch):
    workload = FakeWorkload()
    events = []
    result = run_setup_only(monkeypatch, workload, events)
    assert result is None and workload.prepared
    assert events == [("before_prepare", None), ("prepared", None)]


def test_run_load_reports_a_failed_setup_before_it_raises(monkeypatch):
    events = []
    with pytest.raises(RuntimeError, match="setup deploy expired"):
        run_setup_only(monkeypatch, FakeWorkload(RuntimeError("setup deploy expired")), events)
    assert events == [("before_prepare", None), ("prepare_failed", None)]
