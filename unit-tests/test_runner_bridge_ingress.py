"""The Docker bridge ingress rule in cloud-init-runner.yml.tmpl.

f1r3node-rust CI run 46716485999: on the OCI runners every test_slash.py case
failed on the docker legs with "did not deliver a handshake response". The P2P
client listens on the shard network's gateway, and the stock OCI Ubuntu INPUT
chain rejects the nodes' dial-back. The block under test accepts input from the
Docker bridge interfaces only.

Same harness shape as test_runner_oom_shield.py: the real block is extracted
from the template and run under bash with `iptables` stubbed. No VM, no root.
"""

import subprocess
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = REPO_ROOT / "ci" / "oci-runners" / "cloud-init-runner.yml.tmpl"

_START = "# Docker bridge ingress."
_END = 'log "=== Configure runner'


def _extract_block() -> str:
    text = TEMPLATE.read_text()
    start = text.index(_START)
    end = text.index(_END, start)
    body = text[start:end]
    return "\n".join(line[6:] if line.startswith("      ") else line for line in body.splitlines())


def _run_block(*, present=(), insert_fails=False, has_iptables=True):
    """Run the real block with a stub ``iptables`` that records each call.
    ``present`` names the bridges whose ACCEPT rule already exists."""
    with tempfile.TemporaryDirectory() as tmp:
        calls = Path(tmp) / "calls"
        calls.touch()
        stub = "\n".join(
            [
                "iptables() {",
                f'  echo "$*" >> "{calls}"',
                '  case "$1" in',
                "    -C) for b in " + " ".join(present or ("__none__",)) + "; do",
                '          [ "$4" = "$b" ] && return 0',
                "        done; return 1 ;;",
                f"    -I) {'return 1' if insert_fails else 'return 0'} ;;",
                '    -S) echo "-P INPUT ACCEPT" ;;',
                "  esac",
                "}",
            ]
        )
        script = "\n".join(
            [
                "set -euo pipefail",
                'log() { echo "LOG: $*"; }',
                stub if has_iptables else "command() { return 1; }",
                _extract_block(),
                'echo "BLOCK-DONE"',
            ]
        )
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
        return proc.returncode, proc.stdout + proc.stderr, calls.read_text().splitlines()


def test_accepts_input_from_docker_bridges_only():
    code, out, calls = _run_block()

    assert code == 0
    assert "BLOCK-DONE" in out
    inserts = [c for c in calls if c.startswith("-I")]
    assert inserts == [
        "-I INPUT 1 -i docker0 -j ACCEPT",
        "-I INPUT 1 -i br-+ -j ACCEPT",
    ]


def test_existing_rule_is_not_added_again():
    code, _, calls = _run_block(present=("docker0", "br-+"))

    assert code == 0
    assert not [c for c in calls if c.startswith("-I")]


def test_failed_insert_is_logged_not_fatal():
    code, out, _ = _run_block(insert_fails=True)

    assert code == 0
    assert "BLOCK-DONE" in out
    assert "WARN: could not accept INPUT from br-+" in out


def test_missing_iptables_is_logged_not_fatal():
    code, out, _ = _run_block(has_iptables=False)

    assert code == 0
    assert "BLOCK-DONE" in out
    assert "WARN: iptables not found" in out
