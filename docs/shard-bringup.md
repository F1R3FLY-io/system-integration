# Bringing up a multi-host shard

One node per instance across the three fault domains of `us-sanjose-1`, plus a
driver instance for load and fleet watching. Every run uses the same
configuration; a run is named once and that name selects its state, its
genesis material and its keys.

The pieces:

| | |
|---|---|
| `infra/shard/` | OpenTofu: compartment, VCN, subnet, security list, instances. One workspace per run |
| `scripts/shard-setup.sh` | keys, the genesis pair, one `.env.shard` per host |
| `scripts/shard-push.sh` | ships compose, conf, genesis and env to every host |
| `scripts/shard-health.sh` | differential health across the whole fleet |
| `scripts/shard-alert-webhook.sh` | installs the Discord webhook the driver's alerts go to |
| `scripts/shard-collect.sh` | pulls the run's evidence to the workstation; run before teardown |
| `conf/shard.conf` | the node config every host mounts |
| `compose/f1r3node-rust-{boot,validator,readonly}.yml` | one role per file |

Hosts hold **no git checkout**. Everything they run is pushed from one
workstation, because a per-host clone drifts: shard02's five hosts each carry a
dirty checkout that `git pull` now refuses, and nothing reported it.

## Run names

A run name is the OpenTofu workspace name and the `--shard` argument of every
script. It is also the VCN's DNS label, so it is a lowercase letter followed by
up to 14 lowercase letters or digits. Per run:

| Path | Holds | Committed |
|---|---|---|
| `infra/shard/terraform.tfstate.d/<run>/` | the run's state | no |
| `infra/shard/runs/<run>.tfvars` | optional overrides: topology, shape, disk | no |
| `genesis-shard/<run>/` | the genesis pair | no |
| `shard-keys/<run>/` | validator and ceremony keys, per-host env files | no |

Every `tofu` command for a run sets `TF_WORKSPACE=<run>` rather than running
`tofu workspace select`, so two runs worked on from the same checkout cannot
switch each other's state. The default workspace is not a run: plan refuses it.

## Prerequisites

- `oci` CLI configured with API-key auth (`~/.oci/config`), region
  `us-sanjose-1`.
- OpenTofu >= 1.6 on `PATH` or at `~/bin/tofu`.
- An SSH keypair; `infra/shard/variables.tf` defaults to
  `~/.ssh/rgb-oracle.pub`.
- `node_cli` for key generation. Use a **published release**, not a working
  clone: `services/rust-client/target/release/node_cli`, or pass `--node-cli`.
- `infra/shard/tenancy.auto.tfvars` with `tenancy_ocid`. It is gitignored
  because this repository is public, and every run reads it.

## 1. Provision

```bash
cd infra/shard
tofu init                                  # once per checkout
tofu workspace new <run>                   # once per run
TF_WORKSPACE=<run> tofu apply              # add -var-file=runs/<run>.tfvars for overrides
```

The default topology is in `variables.tf`: boot, `validator1`-`validator4` and
`observer1`-`observer2`. A run that needs another shape sets `nodes` in its
tfvars file. Node keys must match the roles `shard-setup.sh` generates —
`boot`, `validator<N>`, `observer<N>` — and a node that keeps every block from
genesis needs a larger `boot_gbs`:

```hcl
nodes = {
  boot       = { role = "boot", fd = 1, advertise = "rnode.bootstrap" }
  validator1 = { role = "validator", fd = 1, advertise = "rnode.validator1" }
  validator2 = { role = "validator", fd = 2, advertise = "rnode.validator2" }
  validator3 = { role = "validator", fd = 3, advertise = "rnode.validator3" }
  observer1  = { role = "observer", fd = 2, advertise = "rnode.readonly1", boot_gbs = 500 }
}
```

**Expect the apply to fail partway and to be re-run.** The tenancy's binding
limit is OCI's daily instance-*creation* cap, which rejects a large fraction of
launches and is invisible to the Console and the API. The instances use
`for_each`, so a re-apply creates only what is missing and never renumbers a
node that already exists. Provisioning across two days is normal, not a fault.

What it creates: a dedicated compartment `f1r3fly-<run>-exp`, a VCN at
`10.1.0.0/16` (every pre-existing VCN in the tenancy is `10.0.0.0/16`, so none
of them can ever peer), one public subnet, and a security list that admits SSH
from anywhere, `40400-40405` and cAdvisor's 8080 from inside the VCN, and
**40401 and 40403 from anywhere** for off-VCN clients.

Those two are listed as single-port rules rather than one `40401-40403` range,
because a range would also admit 40402. Peer protocol (40400) and discovery
(40404) stay VCN-only: opening them publicly adds exposure and buys a client
nothing.

Cloud-init installs Docker, `jq`, `gdb` and `sysstat`, and opens the same ports
in the host firewall: `40400-40405` from the VCN, 40401 and 40403 from
anywhere. The firewall step is load-bearing: the OCI Ubuntu image ships an INPUT
policy that admits little beyond SSH, so an open security list alone does not
make a node reachable. sysstat samples every minute from first boot
(`sar -r -B -d -u`), so a host's memory, paging and disk around a stall can be
read afterwards, and the journal is persistent, so kernel OOM kills and watchdog
failures survive the reset a hung host needs.

Monitoring is part of every run, with nothing to start by hand. Each node host
runs cAdvisor for per-container memory, CPU and I/O; the driver runs Prometheus
(30-day retention) and Grafana, which scrape every node's `/metrics`, each
validator's deploy-queue `/queue/metrics` and every cAdvisor from first boot,
so the record starts before genesis. The scrape targets are rendered from the
run's `nodes`, so changing the topology replaces the driver and its history.

Alerts are evaluated from first boot too (`infra/shard/monitoring/alerts.yml`):
finality stalled, a node or host unreachable, a node container above 80% of its
memory limit (or of host memory when unlimited), a node restarted or OOM-killed,
and the cold-GC mutex held over a minute applying retirements. The driver's
Alertmanager sends them to a Discord webhook, which is a secret and so never
travels in cloud-init. Install it once the driver is up and **before genesis**:
an alert that fires while no webhook is installed fails and is re-sent only
hourly.

```bash
./scripts/shard-alert-webhook.sh --shard <run> --webhook-file <mode-600 file holding the URL>
```

To run a shard with no off-VCN client, remove the two `0.0.0.0/0` TCP rules from
`oci_core_security_list.shard` and the two matching lines from
`cloud-init.yml.tftpl` before the first apply. Editing cloud-init later puts
every instance in the plan; see §8.

## 2. Genesis material

```bash
./scripts/shard-setup.sh --shard <run> --network-id f1r3fly-<run> \
  --validators 4 --observers 2 --faucets 2 --dev-wallets 2
```

`--validators` and `--observers` must match the run's `nodes`. Add
`--node-mem-limit 12g` (on 16 GB hosts) to bound each node container below the
host's memory: a node that runs away is then killed and restarted inside its own
cgroup and recorded as `OOMKilled`, while the host stays reachable. Writes validator
and ceremony keys to `shard-keys/<run>/`, the genesis pair to
`genesis-shard/<run>/`, and a `.env.shard` per host at mode 600. Both trees are
gitignored.

Note the **genesis sha256** it prints. Every host must hold a byte-identical
pair; `shard-push.sh` re-checks the digest on each host after copying.

Re-running reuses existing keys rather than regenerating them — new keys after
genesis would produce validators absent from the bond set.

`required-signatures` is set in **two** places and the CLI flag wins:
`conf/shard.conf` and `REQUIRED_SIGNATURES` in the boot env file, which the boot
compose file passes as `--required-signatures`. The generator writes the latter
for you. It must be strictly less than the bonded count — the ceremony rejects
`bonds.len() <= required_sigs` — so N validators means at most **N − 1**.

## 3. Start the bootstrap alone

Boot's node id is generated with its TLS certificate, so no other host can be
configured until it is running.

```bash
./scripts/shard-push.sh --shard <run> \
  --image f1r3flyindustries/f1r3fly-rust@sha256:<digest> --only boot

ssh ubuntu@<boot public ip>
cd ~/system-integration
docker compose --env-file .env.shard -f compose/f1r3node-rust-boot.yml up -d
curl -s http://localhost:40403/api/status | grep -o '"address":"[^"]*"'
```

The `address` field is the complete `rnode://` string; the 40 hex characters
before the `@` are the node id.

A private image needs `--registry-user` and `--registry-token-file`; each host
logs in, pulls and logs out, so no host keeps the credential.

If the run's hosts span architectures, pin the **manifest-list** digest, never
a per-arch one — `docker image inspect` surfaces per-arch digests, and one of
those breaks every host of the other architecture. The digest is also permanent
for the chain's life: the block hash is a Merkle construction with no migration
path, so a node on newer code cannot validate older blocks. Upgrading means
re-genesis.

## 4. Start the rest

```bash
./scripts/shard-push.sh --shard <run> \
  --image f1r3flyindustries/f1r3fly-rust@sha256:<digest> \
  --bootstrap-id <40 hex> --skip boot
```

Then on each validator host, and after them each observer host:

```bash
cd ~/system-integration
docker compose --env-file .env.shard -f compose/f1r3node-rust-validator.yml up -d
# observers:
docker compose --env-file .env.shard -f compose/f1r3node-rust-readonly.yml up -d
```

The ceremony completes when `required-signatures` validators have approved
boot's genesis block. Until then every node logs approval traffic and no blocks.

Container names are role-fixed (`rnode.bootstrap`, `rnode.validator`,
`rnode.readonly`) while advertised names are per-host, so
`docker logs rnode.validator3` fails on the host running validator3 — it is
`docker logs rnode.validator` there.

## 5. Verify health

A container healthcheck proves nothing about the chain: it reported `healthy` on
a node at `lastFinalizedBlockNumber: -1`, and on all five nodes of an earlier
shard through four days of zero finalization. Judge a node by whether its height
advances.

```bash
./scripts/shard-health.sh --shard <run> --samples 3 --interval 30
```

It reads every node's own loopback over SSH, prints a row per node and the
fleet differences below it, and exits non-zero if the maximum height did not
advance between the first and last sample. Two samples are the minimum that
distinguishes a live chain from a wedged one — a wedged chain also shows every
node in agreement.

Prometheus, Alertmanager and Grafana listen on the driver's loopback only. Reach
them through an SSH tunnel, then open `http://localhost:9090`,
`http://localhost:9093` and `http://localhost:3000`:

```bash
ssh -L 9090:localhost:9090 -L 9093:localhost:9093 -L 3000:localhost:3000 ubuntu@<driver public ip>
```

Per node, from `http://localhost:40403/api/status`:

| Field | Healthy |
|---|---|
| `networkId` | `f1r3fly-<run>` on every node — a mismatch completes TCP and TLS, then discards every message |
| `lastFinalizedBlockNumber` | advancing between samples |
| `peers` | node count − 1 |
| `isReady` | `true` |

Across the fleet, the figures that matter are **differences**, because every
failure seen so far was invisible in absolute values:

| Don't read | Read |
|---|---|
| LFB per node | spread = max − min across all nodes |
| LFB | `tip − LFB` |
| blocks per validator | share against 1/N |
| `mem_available` | container anon memory (`mem_available` read *higher* during an earlier shard's collapse) |
| in-flight count | in-flight against the 512 cap |

For reference, shard02 at three validators and a 5 s tick runs 17-24 blocks/min
with `tip − LFB` of 1-2, an LFB spread of at most 3 blocks, production within
0.1% of even, and container anon memory of 750 MB rising to 2.1 GB over three
weeks.

A correct node emits **zero** WARN or ERROR. A *joining* node emits around 100
WARN/min and is healthy — it has no history, so it has gapped height maps and
unheld parents.

## 6. Collect evidence

```bash
./scripts/shard-collect.sh --shard <run>
```

Pulls into `shard-evidence/<run>/` (gitignored): from each node host its node
log files, container logs, full and kernel journal, per-minute sysstat history,
container state (restart count, `OOMKilled`) with keys stripped, status and
metrics; from the driver a Prometheus snapshot and the harness's output
(`--driver-runs`, default `~/runs`). Log files accumulate across pulls and only
those changed since the last one are copied, so run it whenever something
worth keeping happens, not just at the end.

## 7. Teardown

**Collect first.** `tofu destroy` deletes every disk, and with them every log
and the Prometheus history; an earlier shard's evidence was lost exactly this
way.

```bash
./scripts/shard-collect.sh --shard <run>
cd infra/shard
TF_WORKSPACE=<run> tofu destroy
tofu workspace delete <run>                # only once destroy has emptied the state
```

This is why the state matters. Without it, teardown becomes picking resources
out of the Console one at a time — which is what an earlier shard's removal
was, down to four leftover ingress rules in a shared security list. Then remove
the run's `genesis-shard/<run>/` and `shard-keys/<run>/`.

## 8. Changing client access on a running shard

Two layers must agree, and they are changed separately.

**The security list** carries the two `0.0.0.0/0` rules shown in step 1. A
change there is in-place: the plan must read `1 to change, 0 to destroy` and
name only `oci_core_security_list.shard`. If it proposes anything to an
instance, stop — a replaced instance loses its TLS identity, and boot's node id
is in every peer's `--bootstrap`.

**The host firewall** cannot be changed through OpenTofu on a running shard,
because `metadata.user_data` is an instance attribute and editing cloud-init
puts every instance in the plan. Change it over SSH instead, idempotently:

```bash
for p in 40401 40403; do
  sudo iptables -C INPUT -p tcp --dport $p -j ACCEPT 2>/dev/null \
    || sudo iptables -I INPUT 1 -p tcp --dport $p -j ACCEPT
done
sudo netfilter-persistent save
```

**Before opening anything, confirm 40402 and 40405 are bound to loopback on
every host:**

```bash
docker port "$(docker ps --format '{{.Names}}' | head -1)" | grep -E '4040[25]/tcp'
# each must read 127.0.0.1:4040x, never 0.0.0.0
```

That binding is what keeps `propose` and the admin API off the network. The
security list is the second layer and the host firewall the third; with all
three, those two ports are refused from outside even though the compose file
publishes them.

Verify from outside the VCN, per node: 40401 accepts a connection, 40403 answers
`/api/status` with the right `networkId`, and 40402 and 40405 are refused.

**To close them**, delete the two `0.0.0.0/0` rules from the security list,
apply, then on each host `sudo iptables -D INPUT -p tcp --dport 40401 -j ACCEPT`,
the same for 40403, and `sudo netfilter-persistent save`.

## Traps

- **`--network-id` is mandatory and silent when wrong.** A mismatched node
  completes TCP and TLS and then discards every message. It looks like a dead
  tunnel.
- **`docker inspect` exposes the validator private key** in `.Config.Cmd`, even
  with `.env.shard` at mode 600. Anyone given shell on a host as `ubuntu` can
  read it; outside collaborators get a restricted user instead.
- **TLS identity is generated into the volume**, not bind-mounted. Back up
  boot's `node.certificate.pem` and `node.key.pem` — its node id is in every
  peer's `--bootstrap` and every client's.
- **Restart discipline: stop all, then start.** A rolling restart re-propagates
  dead peer entries.
- **Advertised names are short hostnames** resolved by the `/etc/hosts` block
  the push script installs. A node advertising a bare address breaks the client
  path, which cannot remap an address.
- **Genesis values are permanent.** FTT, epoch length, quarantine, the bond set
  and the block-hash format cannot change without a new chain. `shard-name`
  stays at the node default `root`, because the client hardcodes `root` inside
  the signed deploy projection.
