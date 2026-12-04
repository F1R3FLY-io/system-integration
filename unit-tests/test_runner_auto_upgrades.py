"""Automatic apt upgrades on the OCI ephemeral runners.

f1r3node-rust CI run 47391951628: about 12 minutes after an arm64 runner
booted, runc could not start a container because systemd dropped its D-Bus
call. The likely cause is an automatic upgrade that made systemd re-execute.
cloud-init-golden.yml masks the apt units in the baked image, and
cloud-init-runner.yml.tmpl masks them again for images baked before that.

Same harness shape as test_runner_bridge_ingress.py: the real runner block is
extracted from the template and run under bash with `systemctl`, `pgrep` and
`sleep` stubbed. No VM, no root.
"""

import base64
import re
import subprocess
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
OCI_DIR = REPO_ROOT / "ci" / "oci-runners"
TEMPLATE = OCI_DIR / "cloud-init-runner.yml.tmpl"
GOLDEN = OCI_DIR / "cloud-init-golden.yml"
SSH_KEY = OCI_DIR / "ssh-authorized-key.pub"

_START = "# Mask auto-upgrades"
_END = "# Docker bridge ingress."
_UNITS = {
    "apt-daily.timer",
    "apt-daily-upgrade.timer",
    "apt-daily.service",
    "apt-daily-upgrade.service",
    "unattended-upgrades.service",
}
# OCI limits the instance metadata, user_data (base64) and ssh_authorized_keys
# together, to 32,000 bytes.
_OCI_METADATA_LIMIT = 32_000


def _extract_block() -> str:
    text = TEMPLATE.read_text()
    start = text.index(_START)
    end = text.index(_END, start)
    body = text[start:end]
    return "\n".join(line[6:] if line.startswith("      ") else line for line in body.splitlines())


def _run_block(*, busy_polls=0, systemctl_fails=False):
    """Run the real block with stubs that record each call. apt stays busy for
    ``busy_polls`` checks of ``systemctl is-active``."""
    with tempfile.TemporaryDirectory() as tmp:
        calls = Path(tmp) / "calls"
        calls.touch()
        polls = Path(tmp) / "polls"
        polls.write_text("0")
        script = "\n".join(
            [
                "set -euo pipefail",
                'log() { echo "LOG: $*"; }',
                "systemctl() {",
                f'  echo "systemctl $*" >> "{calls}"',
                '  if [ "$1" = is-active ]; then',
                f'    n=$(cat "{polls}"); echo $((n + 1)) > "{polls}"',
                f'    [ "$n" -lt {busy_polls} ]; return',
                "  fi",
                f"  {'return 1' if systemctl_fails else 'return 0'}",
                "}",
                f'pgrep() {{ echo "pgrep $*" >> "{calls}"; return 1; }}',
                f'sleep() {{ echo "sleep $*" >> "{calls}"; }}',
                _extract_block(),
                'echo "BLOCK-DONE"',
            ]
        )
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
        return proc.returncode, proc.stdout + proc.stderr, calls.read_text().splitlines()


def _masked(calls):
    units = set()
    for call in calls:
        words = call.split()
        if words[:2] == ["systemctl", "mask"]:
            units.update(w for w in words[2:] if not w.startswith("-"))
    return units


def test_masks_every_apt_unit_and_stops_only_the_timers():
    code, out, calls = _run_block()

    assert code == 0
    assert "BLOCK-DONE" in out
    assert _masked(calls) == _UNITS
    assert "systemctl mask --now apt-daily.timer apt-daily-upgrade.timer" in calls
    stopped = [c for c in calls if "--now" in c or c.startswith("systemctl stop")]
    assert all("service" not in c for c in stopped)
    assert "LOG: APT: auto-upgrades masked; waited 0s" in out


def test_waits_until_a_running_upgrade_finishes():
    code, out, calls = _run_block(busy_polls=3)

    assert code == 0
    assert calls.count("sleep 10") == 3
    assert "LOG: APT: auto-upgrades masked; waited 30s" in out


def test_gives_up_after_900_seconds_and_goes_on():
    code, out, calls = _run_block(busy_polls=10_000)

    assert code == 0
    assert "BLOCK-DONE" in out
    assert calls.count("sleep 10") == 90
    assert "LOG: APT: auto-upgrades masked; waited 900s" in out


def test_a_failed_mask_is_logged_and_does_not_stop_the_bootstrap():
    code, out, _ = _run_block(systemctl_fails=True)

    assert code == 0
    assert "BLOCK-DONE" in out
    assert "LOG: WARN: apt timers" in out
    assert "LOG: WARN: apt units" in out


def test_the_golden_image_masks_the_same_units_and_turns_off_apt_periodic():
    text = GOLDEN.read_text()
    match = re.search(r'apt_units="([^"]+)"', text)

    assert match
    assert set(match.group(1).split()) == _UNITS
    assert "systemctl mask $apt_units" in text
    assert 'APT::Periodic::Update-Package-Lists "0";' in text
    assert 'APT::Periodic::Unattended-Upgrade "0";' in text
    assert text.index("Disable automatic apt upgrades") < text.index("apt-get update")


def test_the_rendered_runner_user_data_fits_the_oci_metadata_limit():
    long_name = "ci-eph-f1r3node-rust-arm64-20261204-182040-5d5dc6"
    values = {
        "__REG_TOKEN__": "A" * 100,
        "__GH_REPO__": "F1R3FLY-io/f1r3node-rust",
        "__RUNNER_NAME__": long_name,
        "__RUNNER_LABELS__": (
            f"self-hosted,linux,ARM64,f1r3fly-rust-ci-ephemeral,oracle-cloud,{long_name}-dedicated"
        ),
        "__RUNNER_IDLE_TIMEOUT_SECS__": "2700",
        "__RUNNER_VERSION__": "2.335.1",
        "__RUNNER_ARCH__": "arm64",
    }
    rendered = TEMPLATE.read_text()
    for key, value in values.items():
        rendered = rendered.replace(key, value)
    user_data = base64.b64encode(rendered.encode())
    overhead = len('{"user_data":"","ssh_authorized_keys":""}')

    assert len(user_data) + SSH_KEY.stat().st_size + overhead < _OCI_METADATA_LIMIT
