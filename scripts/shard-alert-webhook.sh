#!/usr/bin/env bash
# Installs the Discord webhook the driver's Alertmanager sends a run's alerts
# to. The URL is a secret, so it never travels in cloud-init (instance metadata,
# OpenTofu state): it is read from a local file and piped over SSH into a file
# only Alertmanager's uid can read. Alertmanager reads it at send time, so no
# restart is needed and re-running replaces it.
#
#   ./shard-alert-webhook.sh --shard <run> --webhook-file ~/.config/f1r3fly/alert-webhook

set -euo pipefail

SHARD=""
WEBHOOK_FILE=""
SSH_KEY="$HOME/.ssh/rgb-oracle"

die() { printf 'shard-alert-webhook: %s\n' "$1" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --shard)        SHARD="${2:-}"; shift 2 ;;
    --webhook-file) WEBHOOK_FILE="${2:-}"; shift 2 ;;
    --ssh-key)      SSH_KEY="${2:-}"; shift 2 ;;
    -h|--help)      sed -n '2,8p' "$0"; exit 0 ;;
    *)              die "unknown argument: $1" ;;
  esac
done

[ -n "$SHARD" ]        || die "--shard is required"
[ -n "$WEBHOOK_FILE" ] || die "--webhook-file is required"
[ -r "$WEBHOOK_FILE" ] || die "cannot read $WEBHOOK_FILE"
grep -q '^https://' "$WEBHOOK_FILE" || die "$WEBHOOK_FILE does not hold an https URL"

REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
TOFU=${TOFU:-$(command -v tofu || printf '%s' "$HOME/bin/tofu")}
[ -x "$TOFU" ] || die "tofu not found; set TOFU=/path/to/tofu"

DRIVER_IP=$(TF_WORKSPACE="$SHARD" "$TOFU" -chdir="$REPO_ROOT/infra/shard" output -json driver | jq -r .public_ip) \
  || die "could not read the driver output of workspace $SHARD"
[ -n "$DRIVER_IP" ] && [ "$DRIVER_IP" != null ] || die "workspace $SHARD has no driver address"

# 65534 is the uid Alertmanager runs as inside its container.
tr -d '[:space:]' < "$WEBHOOK_FILE" | ssh -i "$SSH_KEY" -o ConnectTimeout=15 \
  -o StrictHostKeyChecking=accept-new -o BatchMode=yes "ubuntu@$DRIVER_IP" '
    set -e
    sudo sh -c "umask 077; cat > /opt/shard-monitoring/secrets/discord-webhook.new
      chown 65534:65534 /opt/shard-monitoring/secrets/discord-webhook.new
      mv /opt/shard-monitoring/secrets/discord-webhook.new /opt/shard-monitoring/secrets/discord-webhook"
  ' || die "could not install the webhook on the driver ($DRIVER_IP)"

printf 'installed alert webhook on %s driver %s\n' "$SHARD" "$DRIVER_IP"
