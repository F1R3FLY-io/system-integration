"""A load run's outcomes are written while it runs: cumulative progress rows
and an append-only deploy ledger, so a run stopped before its end keeps what
it reached."""

import importlib
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "integration-tests"))

load_run = importlib.import_module("test.infra.load_run")


class _Tracker:
    def __init__(self):
        self.counts = {
            "tracked": 0,
            "finalized": 0,
            "terminal": {},
            "unsettled": 0,
            "rejected_once": 0,
            "by_kind": {},
        }

    def progress_counts(self):
        return dict(self.counts)


class _Sampler:
    def __init__(self):
        self.windows = []

    def window(self, start, end):
        self.windows.append((start, end))
        return {"finality": {"advanced": 3}}


def _submitter(submitted=0, refused=0, errors=()):
    return SimpleNamespace(
        stats=SimpleNamespace(submitted=submitted, refused=refused, errors=list(errors))
    )


def _reporter(rows, interval=3600.0, resubmitter=None):
    return load_run.ProgressReporter(rows.append, _Tracker(), _Sampler(), interval, resubmitter)


def test_totals_add_finished_steps_to_the_running_one():
    rows = []
    reporter = _reporter(rows)
    first = _submitter(submitted=10, refused=2, errors=["e"])
    reporter.begin_step("light@1", first)
    reporter.end_step()
    second = _submitter(submitted=4, refused=1)
    reporter.begin_step("light@2", second)
    row = reporter.row(time.time())
    assert row["stage"] == "progress"
    assert row["phase"] == "light@2"
    assert (row["submitted"], row["refused"], row["submit_errors"]) == (14, 3, 1)


def test_the_drain_keeps_every_step_total():
    rows = []
    reporter = _reporter(rows)
    reporter.begin_step("light@1", _submitter(submitted=7))
    reporter.end_step()
    row = reporter.row(time.time())
    assert row["phase"] == "drain"
    assert row["submitted"] == 7


def test_each_row_reads_health_since_the_previous_row():
    rows = []
    sampler = _Sampler()
    reporter = load_run.ProgressReporter(rows.append, _Tracker(), sampler, 3600.0)
    reporter.row(100.0)
    reporter.row(160.0)
    assert sampler.windows[1] == (100.0, 160.0)


def test_rows_carry_the_tracker_counts_and_resubmitter_outcomes():
    rows = []
    resubmitter = SimpleNamespace(outcomes={"light@1": {"accepted": 2, "abandoned": 1}})
    tracker = _Tracker()
    tracker.counts.update(tracked=5, finalized=3, terminal={"EXPIRED": 1}, unsettled=1)
    reporter = load_run.ProgressReporter(rows.append, tracker, _Sampler(), 3600.0, resubmitter)
    row = reporter.row(time.time())
    assert (row["tracked"], row["finalized"], row["unsettled"]) == (5, 3, 1)
    assert row["terminal"] == {"EXPIRED": 1}
    assert row["resubmitted"] == {"light@1": {"accepted": 2, "abandoned": 1}}


def test_the_thread_writes_periodically_and_once_more_on_stop():
    rows = []
    reporter = _reporter(rows, interval=0.05)
    reporter.start()
    time.sleep(0.3)
    reporter.stop()
    written = len(rows)
    assert written >= 3
    time.sleep(0.15)
    assert len(rows) == written


def test_the_ledger_appends_and_ignores_writes_after_close(tmp_path):
    path = tmp_path / "run-deploys-ledger.jsonl"
    ledger = load_run.JsonlAppender(str(path))
    threads = [
        threading.Thread(target=ledger.write, args=({"deploy_id": f"d{i}"},)) for i in range(20)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ledger.close()
    ledger.write({"deploy_id": "after-close"})
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert sorted(r["deploy_id"] for r in lines) == sorted(f"d{i}" for i in range(20))
