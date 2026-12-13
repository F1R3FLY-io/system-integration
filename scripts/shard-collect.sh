#!/usr/bin/env bash
# Pulls a run's evidence to this workstation: from every node host its node
# logs, container logs, journal, per-minute sysstat history, container state
# (restarts, OOM kills), status and metrics; from the driver a Prometheus
# snapshot and the load harness's output. Run it whenever something worth
# keeping happens, and always before `tofu destroy`, which deletes every disk.
#
#   ./shard-collect.sh --shard <run>
#   ./shard-collect.sh --shard <run> --only validator3,observer1 --no-prometheus
#
# Evidence lands in shard-evidence/<run>/ (gitignored). Node log files
# accumulate there across runs of this script: each pull copies only the log
# files changed since the newest one already held, so rotated files are copied
# once. Point-in-time items go to a timestamped directory per host.

set -uo pipefail

SHARD=""
OUT=""
ONLY=""
SSH_KEY="$HOME/.ssh/rgb-oracle"
DRIVER_RUNS="/home/ubuntu/runs"
PROMETHEUS=yes

die() { printf 'shard-collect: %s\n' "$1" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --shard)         SHARD="${2:-}"; shift 2 ;;
    --out)           OUT="${2:-}"; shift 2 ;;
    --only)          ONLY="${2:-}"; shift 2 ;;
    --ssh-key)       SSH_KEY="${2:-}"; shift 2 ;;
    --driver-runs)   DRIVER_RUNS="${2:-}"; shift 2 ;;
    --no-prometheus) PROMETHEUS=no; shift ;;
    -h|--help)       sed -n '2,14p' "$0"; exit 0 ;;
    *)               die "unknown argument: $1" ;;
  esac
done

[ -n "$SHARD" ] || die "--shard is required"

REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
TOFU=${TOFU:-$(command -v tofu || printf '%s' "$HOME/bin/tofu")}
[ -x "$TOFU" ] || die "tofu not found; set TOFU=/path/to/tofu"
: "${OUT:=$REPO_ROOT/shard-evidence/$SHARD}"
STAMP=$(date -u +%Y%m%dT%H%M%SZ)

tofu_output() { TF_WORKSPACE="$SHARD" "$TOFU" -chdir="$REPO_ROOT/infra/shard" output -json "$1"; }
NODES_JSON=$(tofu_output nodes) || die "could not read the nodes output of workspace $SHARD"
DRIVER_IP=$(tofu_output driver | jq -r '.public_ip // empty')

SSH_OPTS=(-i "$SSH_KEY" -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new -o BatchMode=yes)

selected() {
  [ -z "$ONLY" ] && return 0
  case ",$ONLY," in *",$1,"*) return 0 ;; esac
  return 1
}

# Runs on a node host. Writes one tar stream to stdout: the point-in-time
# items under snapshot/, and under logs/ every node log file modified after
# the epoch in $1.
NODE_SCRIPT='
set -u
since="$1"
work=$(mktemp -d)
trap "sudo rm -rf $work" EXIT
mkdir -p "$work/snapshot" "$work/logs"
s="$work/snapshot"
node=$(docker ps -a --format "{{.Names}}" | grep -E "^rnode\.(validator|bootstrap|readonly)$" | head -1)
# The command line and environment carry the validator private key.
docker ps -a --format "{{.Names}}" | while read -r c; do
  docker inspect "$c" | jq "map(del(.Path, .Args, .Config.Cmd, .Config.Env, .Config.Entrypoint))" \
    > "$s/inspect-$c.json" 2>&1
done
if [ -n "$node" ]; then
  docker logs --timestamps "$node" > "$s/docker-logs-$node.log" 2>&1
  data=$(docker inspect -f "{{range .Mounts}}{{if eq .Destination \"/var/lib/rnode\"}}{{.Source}}{{end}}{{end}}" "$node")
  if [ -n "$data" ]; then
    sudo find "$data/logs" -maxdepth 1 -type f -newermt "@$since" -exec cp -p {} "$work/logs/" \; 2>/dev/null
  fi
fi
if docker ps -a --format "{{.Names}}" | grep -qx rnode.deploy-queue; then
  docker logs --timestamps rnode.deploy-queue > "$s/docker-logs-rnode.deploy-queue.log" 2>&1
fi
curl -s --max-time 20 http://localhost:40403/api/status > "$s/status.json" 2>&1
curl -s --max-time 30 http://localhost:40403/metrics > "$s/metrics.txt" 2>&1
sudo journalctl -o short-iso-precise --no-pager > "$s/journal.log" 2>&1
sudo journalctl -k -o short-iso-precise --no-pager > "$s/journal-kernel.log" 2>&1
sudo cp -rp /var/log/sysstat "$s/sysstat" 2>/dev/null
{ uptime; echo; free -m; echo; df -h; } > "$s/host.txt" 2>&1
sudo chown -R "$(id -u):$(id -g)" "$work"
tar -C "$work" -cf - snapshot logs
'

collect_node() { # collect_node <node> <ip>
  local node="$1" ip="$2" dir="$OUT/$1" since newest
  mkdir -p "$dir/logs" "$dir/$STAMP"
  # Newest log already held, minus a minute for clock skew between hosts.
  newest=$(find "$dir/logs" -type f -printf '%T@\n' | sort -n | tail -1)
  if [ -n "$newest" ]; then
    since=$(( ${newest%.*} - 60 ))
  else
    since=0
  fi
  local tmp
  tmp=$(mktemp -d)
  if ! ssh "${SSH_OPTS[@]}" "ubuntu@$ip" bash -s -- "$since" <<<"$NODE_SCRIPT" | tar -C "$tmp" -xf -; then
    rm -rf "$tmp"
    printf '%-12s FAIL could not collect from %s\n' "$node" "$ip"
    return 1
  fi
  cp -p "$tmp"/logs/* "$dir/logs/" 2>/dev/null
  mv "$tmp"/snapshot/* "$dir/$STAMP/" 2>/dev/null
  local logs
  logs=$(find "$tmp/logs" -type f | wc -l)
  rm -rf "$tmp"
  printf '%-12s ok  %-15s %d log files updated, snapshot %s (%s)\n' \
    "$node" "$ip" "$logs" "$STAMP" "$(du -sh "$dir/$STAMP" | cut -f1)"
}

collect_driver() {
  local dir="$OUT/driver/$STAMP"
  mkdir -p "$dir"
  if [ "$PROMETHEUS" = yes ]; then
    # A TSDB snapshot is a consistent copy taken while Prometheus keeps
    # scraping; the admin API that takes it listens on the driver's loopback.
    if ssh "${SSH_OPTS[@]}" "ubuntu@$DRIVER_IP" '
      set -e
      name=$(curl -sf -X POST http://localhost:9090/api/v1/admin/tsdb/snapshot | jq -r .data.name)
      vol=$(docker inspect -f "{{range .Mounts}}{{if eq .Destination \"/prometheus\"}}{{.Source}}{{end}}{{end}}" prometheus)
      sudo tar -C "$vol/snapshots" -cf - "$name"
      sudo rm -rf "$vol/snapshots/$name"
    ' | tar -C "$dir" -xf -; then
      printf '%-12s ok  prometheus snapshot (%s)\n' driver "$(du -sh "$dir" | cut -f1)"
    else
      printf '%-12s FAIL prometheus snapshot\n' driver
      FAILED=$((FAILED + 1))
    fi
  fi
  if ssh "${SSH_OPTS[@]}" "ubuntu@$DRIVER_IP" "test -d '$DRIVER_RUNS'"; then
    mkdir -p "$dir/runs"
    if ssh "${SSH_OPTS[@]}" "ubuntu@$DRIVER_IP" "tar -C '$DRIVER_RUNS' -cf - ." | tar -C "$dir/runs" -xf -; then
      printf '%-12s ok  harness output %s (%s)\n' driver "$DRIVER_RUNS" "$(du -sh "$dir/runs" | cut -f1)"
    else
      printf '%-12s FAIL harness output %s\n' driver "$DRIVER_RUNS"
      FAILED=$((FAILED + 1))
    fi
  fi
}

mkdir -p "$OUT"
FAILED=0
for node in $(printf '%s' "$NODES_JSON" | jq -r 'keys[]'); do
  selected "$node" || continue
  ip=$(printf '%s' "$NODES_JSON" | jq -r --arg n "$node" '.[$n].public_ip // empty')
  if [ -z "$ip" ]; then
    printf '%-12s NOT PROVISIONED\n' "$node"
    continue
  fi
  collect_node "$node" "$ip" || FAILED=$((FAILED + 1))
done
if [ -n "$DRIVER_IP" ] && selected driver; then
  collect_driver
fi

printf '\nevidence in %s, %d failed\n' "$OUT" "$FAILED"
[ "$FAILED" -eq 0 ]
