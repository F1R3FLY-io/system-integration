"""Where the load harness reads a finalized deploy's result and cost. At
protocol 1, it reads at the deploy's block. At protocol 7, a later block
executes the deploy, so it reads at the last finalized block until the
result appears, and it takes the cost from the node's receipt."""

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "integration-tests"))

workloads = importlib.import_module("test.infra.workloads")
load_run = importlib.import_module("test.infra.load_run")

_DEPLOY = "ab" * 36


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(workloads.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(workloads, "par_value", lambda par: par)


class _Node:
    def __init__(self, receipts=(), finalized=("lfb1",), values=None):
        self.name = "readonly"
        self._receipts = list(receipts)
        self._finalized = list(finalized)
        self.values = values or {}
        self.receipt_reads = 0
        self.read_blocks = []

    def api_get(self, path, timeout=60):
        assert path == f"/deploy/offered/{_DEPLOY}/receipt"
        self.receipt_reads += 1
        return self._receipts.pop(0) if len(self._receipts) > 1 else self._receipts[0]

    def last_finalized_block(self):
        block_hash = self._finalized.pop(0) if len(self._finalized) > 1 else self._finalized[0]
        return SimpleNamespace(blockInfo=SimpleNamespace(blockHash=block_hash))

    def get_deploy_data(self, deploy_id, block_hash=""):
        self.read_blocks.append(block_hash)
        value = self.values.get(block_hash)
        if value is None:
            return None
        return SimpleNamespace(par=[value])

    def deploy_status(self, deploy_id):
        return SimpleNamespace(latestBlockHash=bytes.fromhex("cc" * 32))

    def get_block(self, block_hash):
        raise AssertionError("a protocol 7 read must not use the deploy's block")


def _executed(outcome, comm=3, compute=40):
    return {
        "status": "executed",
        "receipt": {"outcome": outcome, "commPhlo": comm, "computePhlo": compute},
    }


@pytest.mark.parametrize(("version", "later"), [(1, False), (6, False), (7, True), (8, True)])
def test_protocol_7_and_later_execute_deploys_in_a_later_block(version, later):
    assert workloads.executes_later(version) is later


def test_a_completed_receipt_gives_comm_plus_compute_phlo():
    assert workloads.receipt_cost(_Node([_executed("Completed")]), _DEPLOY) == 43


def test_a_receipt_is_read_again_while_the_deploy_waits_to_execute():
    node = _Node([{"status": "ordered"}, {"status": "pending"}, _executed("Completed")])
    assert workloads.receipt_cost(node, _DEPLOY) == 43
    assert node.receipt_reads == 3


@pytest.mark.parametrize(
    "answer",
    [{"status": "notRetained"}, _executed("NotRun"), _executed("NotRun(AlreadyIncluded)")],
)
def test_an_unretained_or_not_run_receipt_gives_no_cost_and_no_error(answer):
    assert workloads.receipt_cost(_Node([answer]), _DEPLOY) is None


@pytest.mark.parametrize("outcome", ["UserFailure", "Exhausted", "Conflicted", "Overdrawn"])
def test_a_run_that_did_not_complete_is_a_deploy_error(outcome):
    with pytest.raises(workloads.DeployError, match=f"outcome {outcome}"):
        workloads.receipt_cost(_Node([_executed(outcome)]), _DEPLOY)


@pytest.mark.parametrize("status", ["unknown", "rejected"])
def test_a_receipt_that_cannot_execute_is_a_deploy_error(status):
    with pytest.raises(workloads.DeployError, match=f"status {status}"):
        workloads.receipt_cost(_Node([{"status": status}]), _DEPLOY)


def test_a_receipt_that_stays_ordered_is_a_deploy_error_after_the_timeout():
    with pytest.raises(workloads.DeployError, match="status ordered"):
        workloads.receipt_cost(_Node([{"status": "ordered"}]), _DEPLOY, timeout=0)


def test_protocol_1_cost_comes_from_the_deploys_block(monkeypatch):
    seen = []
    monkeypatch.setattr(workloads, "executed_cost", lambda node, d, block: seen.append(block) or 9)
    assert workloads.deploy_cost(_Node(), _DEPLOY, "carrier", 1) == 9
    assert seen == ["carrier"]


def test_protocol_7_cost_comes_from_the_receipt():
    assert workloads.deploy_cost(_Node([_executed("Completed")]), _DEPLOY, "carrier", 7) == 43


class _Observing(workloads.Workload):
    name = "value"

    def observe(self, node, deploy_id, index, block_hash):
        value = workloads._deploy_value(node, deploy_id, block_hash)
        return None if value == index else f"reported {value!r}"


def test_protocol_1_observes_at_the_deploys_block():
    node = _Node(values={"carrier": 5})
    assert workloads.observe_executed(_Observing(), node, _DEPLOY, 5, "carrier", 1) is None
    assert node.read_blocks == ["carrier"]


def test_protocol_7_observes_at_the_last_finalized_block_until_the_result_appears():
    node = _Node(finalized=("lfb1", "lfb2", "lfb3"), values={"lfb3": 5})
    assert workloads.observe_executed(_Observing(), node, _DEPLOY, 5, "carrier", 7) is None
    assert node.read_blocks == ["lfb1", "lfb2", "lfb3"]


def test_protocol_7_reports_the_last_problem_after_the_timeout():
    node = _Node(values={"lfb1": 4})
    problem = workloads.observe_executed(_Observing(), node, _DEPLOY, 5, "carrier", 7, timeout=0)
    assert problem == "reported 4"
    assert "carrier" not in node.read_blocks


def _setup(node, version):
    return workloads.SetupContext(
        node=node, key=None, all_nodes=[node], timeout=1, vabn=None, protocol_version=version
    )


def test_setup_reads_a_protocol_1_value_at_the_deploys_block():
    node = _Node(values={"cc" * 32: "rho:id:one"})
    assert _setup(node, 1).deploy_value(_DEPLOY) == "rho:id:one"
    assert node.read_blocks == ["cc" * 32]


def test_setup_reads_a_protocol_7_value_at_the_last_finalized_block():
    node = _Node(finalized=("lfb1", "lfb2"), values={"lfb2": "rho:id:one"})
    assert _setup(node, 7).deploy_value(_DEPLOY) == "rho:id:one"
    assert node.read_blocks == ["lfb1", "lfb2"]


def test_the_outcome_read_uses_the_sessions_protocol(monkeypatch):
    calls = []
    monkeypatch.setattr(
        load_run, "deploy_cost", lambda node, d, block, version: calls.append(version) or 43
    )
    monkeypatch.setattr(
        load_run,
        "observe_executed",
        lambda workload, node, d, index, block, version: calls.append(version) or None,
    )
    record = SimpleNamespace(deploy_id=_DEPLOY, index=5, kind="value")
    assert load_run._read_outcome(_Node(), _Observing(), record, "carrier", 7) == (None, 43)
    assert calls == [7, 7]


class _Key:
    def __init__(self, address):
        self._address = address

    def get_public_key(self):
        return SimpleNamespace(get_vault_address=lambda: self._address)


_KEYS = [_Key("1111sender"), _Key("1111recipient")]


def test_a_protocol_1_transfer_calls_the_system_vault():
    term, _ = workloads.TransferWorkload(_KEYS, 1).term(0, _KEYS[0])
    assert "rho:vault:system" in term and "rho:rev:wallet" not in term
    assert '"1111sender"' in term and '"1111recipient"' in term


def test_a_protocol_7_transfer_calls_the_native_wallet_for_the_deployer():
    term, _ = workloads.TransferWorkload(_KEYS, 7).term(0, _KEYS[0])
    assert "rho:rev:wallet" in term and "rho:vault:system" not in term
    assert 'w!("transfer", (*d, "1111recipient", 1), *resultCh)' in term
    assert "1111sender" not in term


@pytest.mark.parametrize(("version", "wallet"), [(1, False), (7, True)])
def test_a_mix_gives_its_transfer_part_the_sessions_protocol(version, wallet):
    mix = workloads.make_workload(
        "mix", _KEYS, 1, 1, 1, "transfer:1,light:1", protocol_version=version
    )
    term, _ = mix.term(0, _KEYS[0]) if mix.kind(0) == "transfer" else mix.term(1, _KEYS[0])
    assert ("rho:rev:wallet" in term) is wallet


class _ReceiptNode:
    def __init__(self, answers):
        self.answers = answers
        self.read = []

    def api_get(self, path, timeout=60):
        deploy_id = path.split("/")[3]
        self.read.append(deploy_id)
        answer = self.answers[deploy_id]
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_a_failed_deploy_gets_its_receipt_outcome_at_protocol_7():
    node = _ReceiptNode(
        {
            "a": _executed("Conflicted"),
            "b": {"status": "notRetained"},
            "c": RuntimeError("connection refused"),
        }
    )
    rows = [
        {"deploy_id": "a", "terminal": "FAILED"},
        {"deploy_id": "b", "terminal": "FAILED"},
        {"deploy_id": "c", "terminal": "FAILED"},
        {"deploy_id": "d", "terminal": None},
    ]
    out = load_run.with_failed_receipts(rows, node, 7)
    assert [r.get("receipt_outcome") for r in out] == [
        "Conflicted",
        "notRetained",
        "unreadable: connection refused",
        None,
    ]
    assert node.read == ["a", "b", "c"]


def test_no_receipt_is_read_at_protocol_1():
    node = _ReceiptNode({})
    rows = [{"deploy_id": "a", "terminal": "FAILED"}]
    assert load_run.with_failed_receipts(rows, node, 1) == rows
    assert node.read == []


@pytest.mark.parametrize("outcome", ["NotRun", "NotRun(AlreadyIncluded)"])
def test_a_not_run_receipt_does_not_give_a_cause(outcome):
    node = _ReceiptNode({"a": _executed(outcome)})
    assert workloads.receipt_outcome(node, "a") == workloads.RECEIPT_OF_A_LATER_COPY


def test_receipt_reads_stop_at_the_shared_deadline(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(load_run.time, "monotonic", lambda: now[0])

    class _SlowNode(_ReceiptNode):
        def api_get(self, path, timeout=60):
            self.timeouts.append(timeout)
            now[0] += 25.0
            return super().api_get(path, timeout)

    node = _SlowNode({d: _executed("Conflicted") for d in "abcd"})
    node.timeouts = []
    rows = [{"deploy_id": d, "terminal": "FAILED"} for d in "abcd"]
    out = load_run.with_failed_receipts(rows, node, 7, deadline_seconds=60)
    assert [r["receipt_outcome"] for r in out] == [
        "Conflicted",
        "Conflicted",
        "Conflicted",
        load_run.RECEIPT_NOT_READ,
    ]
    assert node.timeouts == [30.0, 30.0, 10.0]
