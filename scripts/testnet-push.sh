#!/usr/bin/env bash
# Ships everything a node host runs: the compose files, conf/shard.conf, the
# genesis pair, and that host's own .env.shard. Hosts hold no git checkout, so
# the fleet cannot drift the way per-host clones do - shard02's five hosts each
# carry a dirty checkout that `git pull` now refuses.
#
# The instance list comes from OpenTofu, so a partial apply pushes to the hosts
# that exist and reports the rest as absent. infra/<shard> holds that OpenTofu
# configuration and is operator-local: it is not committed, because it carries
# tenancy-specific identifiers.
#
#   ./testnet-push.sh --shard <shard> --image <repo>@sha256:... --only boot
#   ./testnet-push.sh --shard <shard> --image <repo>@sha256:... \
#       --bootstrap-id <40 hex> --skip boot
#
# A private image needs --registry-user and --registry-token-file as well; use
# a read-only token, because every host ends up holding it.
#
# --network-id rewrites SHARD_NETWORK_ID on the way out, for a re-genesis that
# reuses the existing keys and genesis pair.
#
# Re-running is the normal way to change a config: it overwrites in place and
# re-verifies the genesis digest. It never restarts a container.

set -euo pipefail

SHARD=""
IMAGE=""
BOOTSTRAP_ID=""
ONLY=""
SKIP=""
SSH_KEY="$HOME/.ssh/rgb-oracle"
REGISTRY_USER=""
REGISTRY_TOKEN_FILE=""
NETWORK_ID=""

die() { printf 'testnet-push: %s\n' "$1" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --shard)        SHARD="${2:-}"; shift 2 ;;
    --image)        IMAGE="${2:-}"; shift 2 ;;
    --bootstrap-id) BOOTSTRAP_ID="${2:-}"; shift 2 ;;
    --only)         ONLY="${2:-}"; shift 2 ;;
    --skip)         SKIP="${2:-}"; shift 2 ;;
    --ssh-key)      SSH_KEY="${2:-}"; shift 2 ;;
    --registry-user)       REGISTRY_USER="${2:-}"; shift 2 ;;
    --registry-token-file) REGISTRY_TOKEN_FILE="${2:-}"; shift 2 ;;
    --network-id)          NETWORK_ID="${2:-}"; shift 2 ;;
    -h|--help)      sed -n '2,16p' "$0"; exit 0 ;;
    *)              die "unknown argument: $1" ;;
  esac
done

[ -n "$SHARD" ] || die "--shard is required"
[ -n "$IMAGE" ] || die "--image is required: pin the manifest-list digest, or hosts of the other architecture cannot pull it"

case "$IMAGE" in
  *@sha256:*) ;;
  *) die "--image must be a digest reference; a tag moves between hosts provisioned on different days" ;;
esac

# A private image needs a pull credential on every host. The token is read from
# a file and piped to `docker login --password-stdin`, so it never appears in a
# command line, in the shell history, or in instance metadata.
if [ -n "$REGISTRY_TOKEN_FILE" ] || [ -n "$REGISTRY_USER" ]; then
  [ -n "$REGISTRY_USER" ]       || die "--registry-user is required with --registry-token-file"
  [ -n "$REGISTRY_TOKEN_FILE" ] || die "--registry-token-file is required with --registry-user"
  [ -r "$REGISTRY_TOKEN_FILE" ] || die "cannot read $REGISTRY_TOKEN_FILE"
fi

REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
INFRA_DIR="$REPO_ROOT/infra/$SHARD"
GENESIS_DIR="$REPO_ROOT/genesis-shard/$SHARD"
ENV_DIR="$REPO_ROOT/shard-keys/$SHARD/env"
TOFU=${TOFU:-$(command -v tofu || printf '%s' "$HOME/bin/tofu")}

[ -d "$INFRA_DIR" ]  || die "no OpenTofu directory at $INFRA_DIR"
[ -x "$TOFU" ]       || die "tofu not found; set TOFU=/path/to/tofu"
[ -f "$GENESIS_DIR/bonds.txt" ] && [ -f "$GENESIS_DIR/wallets.txt" ] \
  || die "genesis pair missing from $GENESIS_DIR (run shard-setup.sh first)"
[ -d "$ENV_DIR" ]    || die "no per-host env files at $ENV_DIR (run shard-setup.sh first)"

# The digest every host must end up holding. Compared on each host after the
# copy: a stale pair makes the ceremony fail or produces a chain the others
# reject, and nothing else in the pipeline would notice.
DIGEST=$(cat "$GENESIS_DIR/bonds.txt" "$GENESIS_DIR/wallets.txt" | sha256sum | cut -d' ' -f1)

NODES_JSON=$("$TOFU" -chdir="$INFRA_DIR" output -json nodes) \
  || die "could not read the nodes output; has tofu apply run?"
HOSTS_BLOCK=$("$TOFU" -chdir="$INFRA_DIR" output -raw etc_hosts_block)

selected() { # selected <node>
  local n="$1"
  if [ -n "$ONLY" ]; then
    case ",$ONLY," in *",$n,"*) ;; *) return 1 ;; esac
  fi
  if [ -n "$SKIP" ]; then
    case ",$SKIP," in *",$n,"*) return 1 ;; esac
  fi
  return 0
}

# shard-setup.sh names an observer's env file after the role the node runs,
# which is readonly<N>, while the instance is observer<N>.
env_role() { # env_role <node>
  case "$1" in
    observer*) printf 'readonly%s' "${1#observer}" ;;
    *)         printf '%s' "$1" ;;
  esac
}

node_field() { # node_field <node> <field>
  printf '%s' "$NODES_JSON" | jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // empty'
}

NODE_NAMES=$(printf '%s' "$NODES_JSON" | jq -r 'keys[]')
PUSHED=0
SKIPPED=0
FAILED=0

for node in $NODE_NAMES; do
  selected "$node" || { SKIPPED=$((SKIPPED + 1)); continue; }

  ip=$(node_field "$node" public_ip)
  if [ -z "$ip" ]; then
    printf '%-12s NOT PROVISIONED\n' "$node"
    SKIPPED=$((SKIPPED + 1))
    continue
  fi

  env_src="$ENV_DIR/.env.shard.$(env_role "$node")"
  if [ ! -f "$env_src" ]; then
    printf '%-12s FAIL no env file at %s\n' "$node" "$env_src"
    FAILED=$((FAILED + 1))
    continue
  fi

  # Each host receives only its own env file, so one compromised host exposes
  # one validator key rather than the shard's.
  env_body=$(sed \
    -e "s|^F1R3FLY_NODE_IMAGE=.*|F1R3FLY_NODE_IMAGE=$IMAGE|" \
    "$env_src")
  if [ -n "$BOOTSTRAP_ID" ]; then
    env_body=$(printf '%s\n' "$env_body" | sed -e "s|^BOOTSTRAP_NODE_ID=.*|BOOTSTRAP_NODE_ID=$BOOTSTRAP_ID|")
  fi
  # Re-genesis on the same keys needs a network id no earlier chain used, and
  # the generator refuses to rewrite a genesis pair that has already run.
  if [ -n "$NETWORK_ID" ]; then
    env_body=$(printf '%s\n' "$env_body" | sed -e "s|^SHARD_NETWORK_ID=.*|SHARD_NETWORK_ID=$NETWORK_ID|")
  fi

  ssh_opts="-i $SSH_KEY -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new -o BatchMode=yes"

  # Log in, pull, log out. The host keeps the image and keeps no credential, so
  # a compromised host cannot reach the registry and compose never needs to
  # pull again - which also means the digest stays pinned.
  if [ -n "$REGISTRY_TOKEN_FILE" ]; then
    if ! ssh $ssh_opts "ubuntu@$ip" "
      set -e
      docker login --username '$REGISTRY_USER' --password-stdin >/dev/null
      docker pull --quiet '$IMAGE' >/dev/null
      docker logout >/dev/null
    " < "$REGISTRY_TOKEN_FILE" 2>/dev/null; then
      ssh $ssh_opts "ubuntu@$ip" 'docker logout >/dev/null 2>&1' </dev/null || true
      printf '%-12s FAIL registry login or pull\n' "$node"
      FAILED=$((FAILED + 1))
      continue
    fi
  fi

  # tar over ssh rather than rsync: the base image does not ship rsync, and a
  # missing dependency would surface host by host.
  if ! tar -C "$REPO_ROOT" -cf - compose conf/shard.conf \
       | ssh $ssh_opts "ubuntu@$ip" 'mkdir -p ~/system-integration && tar -C ~/system-integration -xf -' 2>/dev/null; then
    printf '%-12s FAIL could not copy compose/conf\n' "$node"
    FAILED=$((FAILED + 1))
    continue
  fi

  if ! tar -C "$REPO_ROOT/genesis-shard" -cf - "$SHARD" \
       | ssh $ssh_opts "ubuntu@$ip" 'mkdir -p ~/system-integration/genesis-shard && tar -C ~/system-integration/genesis-shard -xf -' 2>/dev/null; then
    printf '%-12s FAIL could not copy genesis\n' "$node"
    FAILED=$((FAILED + 1))
    continue
  fi

  remote_digest=$(printf '%s\n' "$env_body" | ssh $ssh_opts "ubuntu@$ip" "
    set -e
    umask 077
    cat > ~/system-integration/.env.shard
    chmod 600 ~/system-integration/.env.shard
    sudo sed -i '/# f1r3fly-$SHARD begin/,/# f1r3fly-$SHARD end/d' /etc/hosts
    printf '# f1r3fly-$SHARD begin\n%s\n# f1r3fly-$SHARD end\n' \"\$(cat <<'HOSTS'
$HOSTS_BLOCK
HOSTS
)\" | sudo tee -a /etc/hosts >/dev/null
    cat ~/system-integration/genesis-shard/$SHARD/bonds.txt ~/system-integration/genesis-shard/$SHARD/wallets.txt | sha256sum | cut -d' ' -f1
  " 2>/dev/null) || {
    printf '%-12s FAIL could not write env/hosts\n' "$node"
    FAILED=$((FAILED + 1))
    continue
  }

  if [ "$remote_digest" != "$DIGEST" ]; then
    printf '%-12s FAIL genesis digest %s, expected %s\n' "$node" "$remote_digest" "$DIGEST"
    FAILED=$((FAILED + 1))
    continue
  fi

  printf '%-12s ok  %-15s %s\n' "$node" "$ip" "$(node_field "$node" advertise)"
  PUSHED=$((PUSHED + 1))
done

printf '\ngenesis sha256 %s\npushed %d, skipped %d, failed %d\n' \
  "$DIGEST" "$PUSHED" "$SKIPPED" "$FAILED"
[ "$FAILED" -eq 0 ]
