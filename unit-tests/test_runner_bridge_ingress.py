"""The Docker bridge ingress rule in cloud-init-runner.yml.tmpl.

f1r3node-rust CI run 46716485999: on the OCI runners every test_slash.py case
failed on the docker legs with "did not deliver a handshake response". The P2P
client listens on the shard network's gateway, and the stock OCI Ubuntu INPUT
chain rejects the nodes' dial-back. The block under test accepts only TCP from
the user-defined Docker networks to the client's reply ports.

Same harness shape as test_runner_oom_shield.py: the real block is extracted
from the template and run under bash with `iptables` stubbed. No VM, no root.
"""

import ast
import re
import subprocess
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = REPO_ROOT / "ci" / "oci-runners" / "cloud-init-runner.yml.tmpl"
P2P_CLIENT = REPO_ROOT / "integration-tests" / "test" / "infra" / "p2p_client.py"

_START = "# Docker bridge ingress."
_END = 'log "=== Configure runner'
_RULE = "INPUT -i br-+ -p tcp --dport 40900:40999 -j ACCEPT"


def _extract_block() -> str:
    text = TEMPLATE.read_text()
    start = text.index(_START)
    end = text.index(_END, start)
    body = text[start:end]
    return "\n".join(line[6:] if line.startswith("      ") else line for line in body.splitlines())


def _run_block(*, present=False, insert_fails=False, has_iptables=True):
    """Run the real block with a stub ``iptables`` that records each call.
    ``present`` makes the rule exist already."""
    with tempfile.TemporaryDirectory() as tmp:
        calls = Path(tmp) / "calls"
        calls.touch()
        stub = "\n".join(
            [
                "iptables() {",
                f'  echo "$*" >> "{calls}"',
                '  case "$1" in',
                f"    -C) {'return 0' if present else 'return 1'} ;;",
                f"    -I) {'return 1' if insert_fails else 'return 0'} ;;",
                '    -S) echo "-P INPUT ACCEPT" ;;',
                "  esac",
                "}",
            ]
        )
        # Hide only `command -v iptables`, as on a host without iptables.
        no_iptables = 'command() { [ "$*" = "-v iptables" ] && return 1; builtin command "$@"; }'
        script = "\n".join(
            [
                "set -euo pipefail",
                'log() { echo "LOG: $*"; }',
                stub if has_iptables else no_iptables,
                _extract_block(),
                'echo "BLOCK-DONE"',
            ]
        )
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
        return proc.returncode, proc.stdout + proc.stderr, calls.read_text().splitlines()


def test_accepts_only_tcp_to_the_reply_ports_from_docker_networks():
    code, out, calls = _run_block()

    assert code == 0
    assert "BLOCK-DONE" in out
    assert [c for c in calls if c.startswith("-I")] == [f"-I {_RULE}"]
    assert "-S INPUT" in calls
    assert "LOG: Docker bridge ingress: -P INPUT ACCEPT;" in out


def test_existing_rule_is_not_added_again():
    code, _, calls = _run_block(present=True)

    assert code == 0
    assert calls[0] == f"-C {_RULE}"
    assert not [c for c in calls if c.startswith("-I")]


def test_failed_insert_is_logged_not_fatal():
    code, out, _ = _run_block(insert_fails=True)

    assert code == 0
    assert "BLOCK-DONE" in out
    assert "WARN: could not accept the P2P reply ports from Docker networks" in out


def test_missing_iptables_is_logged_not_fatal():
    code, out, _ = _run_block(has_iptables=False)

    assert code == 0
    assert "BLOCK-DONE" in out
    assert "WARN: iptables not found" in out


def test_rule_ports_match_the_p2p_client_reply_ports():
    """The rule admits exactly the ports the client binds (REPLY_PORTS)."""
    match = re.search(r'P2P_REPLY_PORTS="(\d+):(\d+)"', _extract_block())
    assert match, "the block does not set P2P_REPLY_PORTS"
    tree = ast.parse(P2P_CLIENT.read_text())
    (call,) = [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "REPLY_PORTS" for t in node.targets)
    ]
    assert isinstance(call, ast.Call), "REPLY_PORTS is not a range(...) call"
    start, stop = (ast.literal_eval(arg) for arg in call.args)
    assert (int(match.group(1)), int(match.group(2))) == (start, stop - 1)
