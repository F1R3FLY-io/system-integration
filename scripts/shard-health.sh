#!/usr/bin/env bash
# Fleet health for a one-node-per-host shard, read over SSH from each node's own
# loopback. Reports the DIFFERENCES between nodes, because every failure this
# shard family has produced was invisible in absolute values: a container
# healthcheck reported healthy at lastFinalizedBlockNumber -1 and through four
# days of zero finalization, and host mem_available read higher during a
# cache-starvation collapse than before it.
#
#   ./shard-health.sh --shard <run>
#   ./shard-health.sh --shard <run> --samples 3 --interval 30
#
# Two or more samples are what establish that heights advance. One sample can
# only show that nodes agree, which a wedged chain also does.

set -uo pipefail

SHARD=""
SAMPLES=2
INTERVAL=30
SSH_KEY="$HOME/.ssh/rgb-oracle"

die() { printf 'shard-health: %s\n' "$1" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --shard)    SHARD="${2:-}"; shift 2 ;;
    --samples)  SAMPLES="${2:-}"; shift 2 ;;
    --interval) INTERVAL="${2:-}"; shift 2 ;;
    --ssh-key)  SSH_KEY="${2:-}"; shift 2 ;;
    -h|--help)  sed -n '2,14p' "$0"; exit 0 ;;
    *)          die "unknown argument: $1" ;;
  esac
done

[ -n "$SHARD" ] || die "--shard is required"
[ "$SAMPLES" -ge 1 ] 2>/dev/null || die "--samples must be a positive integer"

REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
INFRA_DIR="$REPO_ROOT/infra/shard"
TOFU=${TOFU:-$(command -v tofu || printf '%s' "$HOME/bin/tofu")}

[ -x "$TOFU" ] || die "tofu not found; set TOFU=/path/to/tofu"

NODES_JSON=$(TF_WORKSPACE="$SHARD" "$TOFU" -chdir="$INFRA_DIR" output -json nodes) \
  || die "could not read the nodes output of workspace $SHARD in $INFRA_DIR"

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

NODE_NAMES=$(printf '%s' "$NODES_JSON" | jq -r 'keys[]')
SSH_OPTS="-i $SSH_KEY -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -o BatchMode=yes"

# One status read plus the newest block's height. tip comes from /api/blocks/1
# because the LFB alone cannot show finalization falling behind production.
probe() { # probe <node> <ip> <outfile>
  local node="$1" ip="$2" out="$3"
  local status tip
  status=$(ssh $SSH_OPTS "ubuntu@$ip" 'curl -s --max-time 8 http://localhost:40403/api/status' 2>/dev/null)
  if [ -z "$status" ]; then
    printf '%s\tUNREACHABLE\n' "$node" > "$out"
    return
  fi
  tip=$(ssh $SSH_OPTS "ubuntu@$ip" 'curl -s --max-time 8 http://localhost:40403/api/blocks/1' 2>/dev/null \
        | grep -o '"blockNumber":[0-9]*' | head -1 | cut -d: -f2)
  printf '%s\t%s\t%s\t%s\t%s\t%s\n' \
    "$node" \
    "$(printf '%s' "$status" | jq -r '.networkId // "?"')" \
    "$(printf '%s' "$status" | jq -r '.lastFinalizedBlockNumber // "?"')" \
    "${tip:-?}" \
    "$(printf '%s' "$status" | jq -r '.peers // "?"')" \
    "$(printf '%s' "$status" | jq -r '.isReady // "?"')" \
    > "$out"
}

sample() { # sample <index>
  local idx="$1" node ip
  for node in $NODE_NAMES; do
    ip=$(printf '%s' "$NODES_JSON" | jq -r --arg n "$node" '.[$n].public_ip // empty')
    [ -n "$ip" ] || continue
    probe "$node" "$ip" "$WORK/$idx.$node" &
  done
  wait
}

report() { # report <index>
  local idx="$1" node line net lfb tip peers ready
  local -a lfbs=()
  local unreachable=0 attaching=0 nets="" worst_lag=0

  printf '%-12s %-20s %10s %10s %6s %6s\n' node network LFB tip peers ready
  for node in $NODE_NAMES; do
    [ -f "$WORK/$idx.$node" ] || continue
    line=$(cat "$WORK/$idx.$node")
    if [ "${line#*UNREACHABLE}" != "$line" ]; then
      printf '%-12s %s\n' "$node" "UNREACHABLE"
      unreachable=$((unreachable + 1))
      continue
    fi
    IFS=$'\t' read -r node net lfb tip peers ready <<EOF
$line
EOF
    printf '%-12s %-20s %10s %10s %6s %6s\n' "$node" "$net" "$lfb" "$tip" "$peers" "$ready"
    case "$nets" in *" $net "*) ;; *) nets="$nets $net " ;; esac
    # A node that has not finished attaching reports -1. Counting it in the
    # spread would report a chain-wide divergence that does not exist.
    case "$lfb" in
      -1)          attaching=$((attaching + 1)) ;;
      ''|*[!0-9]*) ;;
      *)           lfbs+=("$lfb") ;;
    esac
    if [ "${tip:-x}" != "?" ] && [ "${lfb:-x}" != "?" ]; then
      local lag=$((tip - lfb))
      [ "$lag" -gt "$worst_lag" ] && worst_lag=$lag
    fi
  done

  if [ "${#lfbs[@]}" -gt 0 ]; then
    local max min
    max=$(printf '%s\n' "${lfbs[@]}" | sort -n | tail -1)
    min=$(printf '%s\n' "${lfbs[@]}" | sort -n | head -1)
    printf '\nmax LFB %s   spread %s   worst tip-LFB %s   attaching %s   unreachable %s\n' \
      "$max" "$((max - min))" "$worst_lag" "$attaching" "$unreachable"
    printf '%s' "$max" > "$WORK/maxlfb.$idx"
  fi

  # A split network id is the failure that looks like a dead tunnel: the nodes
  # complete TCP and TLS and then discard one another's messages.
  local net_count
  net_count=$(printf '%s' "$nets" | tr ' ' '\n' | grep -c .)
  [ "$net_count" -le 1 ] || printf 'NETWORK ID SPLIT across the fleet:%s\n' "$nets"
}

for i in $(seq 1 "$SAMPLES"); do
  [ "$i" -eq 1 ] || sleep "$INTERVAL"
  printf '=== sample %d of %d  %s\n' "$i" "$SAMPLES" "$(date -u +%H:%M:%SZ)"
  sample "$i"
  report "$i"
  printf '\n'
done

if [ "$SAMPLES" -ge 2 ] && [ -f "$WORK/maxlfb.1" ] && [ -f "$WORK/maxlfb.$SAMPLES" ]; then
  first=$(cat "$WORK/maxlfb.1")
  last=$(cat "$WORK/maxlfb.$SAMPLES")
  elapsed=$(( INTERVAL * (SAMPLES - 1) ))
  printf 'heights %s -> %s over %ss' "$first" "$last" "$elapsed"
  if [ "$last" -gt "$first" ]; then
    printf '  = %s/min  ADVANCING\n' "$(( (last - first) * 60 / elapsed ))"
  else
    printf '  NOT ADVANCING\n'
    exit 1
  fi
fi
