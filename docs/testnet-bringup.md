# Bringing up a long-lived multi-host shard

How `testnet01` is built: 16 instances, one node each — 1 bootstrap, 10
validators, 5 observers — across the three fault domains of `us-sanjose-1`, on
mixed architectures. Written as the procedure for any shard of this shape; the
counts and names are variables.

The pieces:

| | |
|---|---|
| `infra/testnet01/` | OpenTofu: compartment, VCN, subnet, security list, instances |
| `scripts/shard-setup.sh` | keys, the genesis pair, one `.env.shard` per host |
| `scripts/testnet-push.sh` | ships compose, conf, genesis and env to every host |
| `scripts/testnet-health.sh` | differential health across the whole fleet |
| `conf/shard.conf` | the node config every host mounts |
| `compose/f1r3node-rust-{boot,validator,readonly}.yml` | one role per file |

Hosts hold **no git checkout**. Everything they run is pushed from one
workstation, because a per-host clone drifts: shard02's five hosts each carry a
dirty checkout that `git pull` now refuses, and nothing reported it.

## Prerequisites

- `oci` CLI configured with API-key auth (`~/.oci/config`), region
  `us-sanjose-1`.
- OpenTofu >= 1.6 on `PATH` or at `~/bin/tofu`.
- An SSH keypair; `infra/testnet01/variables.tf` defaults to
  `~/.ssh/rgb-oracle.pub`.
- `node_cli` for key generation. Use a **published release**, not a working
  clone: `services/rust-client/target/release/node_cli`, or pass `--node-cli`.
- `infra/testnet01/testnet01.auto.tfvars` with `tenancy_ocid`. It is gitignored
  because this repository is public.

## 1. Provision

```bash
cd infra/testnet01
tofu init
tofu apply
```

**Expect this to fail partway and to be re-run.** The tenancy's binding limit is
OCI's daily instance-*creation* cap, which rejects a large fraction of launches
and is invisible to the Console and the API. The instances use `for_each`, so a
re-apply creates only what is missing and never renumbers a node that already
exists. Provisioning across two days is normal, not a fault.

What it creates: a dedicated compartment, a VCN at `10.1.0.0/16` (every
pre-existing VCN in the tenancy is `10.0.0.0/16`, so none of them can ever
peer), one public subnet, and a security list that admits SSH from anywhere,
`40400-40405` from inside the VCN, and **40401 and 40403 from anywhere** for
off-VCN clients.

Those two are listed as single-port rules rather than one `40401-40403` range,
because a range would also admit 40402. Peer protocol (40400) and discovery
(40404) stay VCN-only: opening them publicly adds exposure and buys a client
nothing.

To run a shard with no off-VCN client at all, delete the two `0.0.0.0/0` TCP
rules from `oci_core_security_list.testnet` and the matching host rules in §7.

Cloud-init installs Docker and opens `40400-40405` **from the VCN** in the host
firewall. That step is load-bearing: the OCI Ubuntu image ships an INPUT policy
that admits little beyond SSH, so an open security list alone does not make a
node reachable.

The same applies to client ports. Cloud-init opens nothing to the internet, so a
host needs the rules in §7 before an off-VCN client can reach 40401 or 40403 —
including a host rebuilt later.

## 2. Genesis material

```bash
./scripts/shard-setup.sh --shard testnet01 --network-id f1r3fly-testnet01 \
  --validators 10 --observers 5 --faucets 2 --dev-wallets 2
```

Writes validator and ceremony keys to `shard-keys/testnet01/`, the genesis pair
to `genesis-shard/testnet01/`, and a `.env.shard` per host at mode 600. Both
trees are gitignored.

Note the **genesis sha256** it prints. Every host must hold a byte-identical
pair; `testnet-push.sh` re-checks the digest on each host after copying.

Re-running reuses existing keys rather than regenerating them — new keys after
genesis would produce validators absent from the bond set.

`required-signatures` is set in **two** places and the CLI flag wins:
`conf/shard.conf` and `REQUIRED_SIGNATURES` in the boot env file, which the boot
compose file passes as `--required-signatures`. The generator writes the latter
for you. It must be strictly less than the bonded count — the ceremony rejects
`bonds.len() <= required_sigs` — so 10 validators means **9**.

## 3. Start the bootstrap alone

Boot's node id is generated with its TLS certificate, so no other host can be
configured until it is running.

```bash
./scripts/testnet-push.sh --shard testnet01 \
  --image f1r3flyindustries/f1r3fly-rust@sha256:<manifest-list digest> --only boot

ssh ubuntu@<boot public ip>
cd ~/system-integration
docker compose --env-file .env.shard -f compose/f1r3node-rust-boot.yml up -d
curl -s http://localhost:40403/api/status | grep -o '"address":"[^"]*"'
```

The `address` field is the complete `rnode://` string; the 40 hex characters
before the `@` are the node id.

Pin the **manifest-list** digest, never a per-arch one — `docker image inspect`
surfaces per-arch digests, and one of those breaks every host of the other
architecture. The digest is also permanent for the chain's life: the block hash
is a Merkle construction with no migration path, so a node on newer code cannot
validate older blocks. Upgrading means re-genesis.

## 4. Start the rest

```bash
./scripts/testnet-push.sh --shard testnet01 \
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

The ceremony completes when 9 of the 10 validators have approved boot's genesis
block. Until then every node logs approval traffic and no blocks.

Container names are role-fixed (`rnode.bootstrap`, `rnode.validator`,
`rnode.readonly`) while advertised names are per-host, so
`docker logs rnode.validator3` fails on the host running validator3 — it is
`docker logs rnode.validator` there.

## 5. Verify health

A container healthcheck proves nothing about the chain: it reported `healthy` on
a node at `lastFinalizedBlockNumber: -1`, and on all five nodes of the previous
shard through four days of zero finalization. Judge a node by whether its height
advances.

```bash
./scripts/testnet-health.sh --shard testnet01 --samples 3 --interval 30
```

It reads every node's own loopback over SSH, prints a row per node and the
fleet differences below it, and exits non-zero if the maximum height did not
advance between the first and last sample. Two samples are the minimum that
distinguishes a live chain from a wedged one — a wedged chain also shows every
node in agreement.

Per node, from `http://localhost:40403/api/status`:

| Field | Healthy |
|---|---|
| `networkId` | `f1r3fly-testnet01` on all 16 — a mismatch completes TCP and TLS, then discards every message |
| `lastFinalizedBlockNumber` | advancing between samples |
| `peers` | 15 |
| `isReady` | `true` |

Across the fleet, the figures that matter are **differences**, because every
failure seen so far was invisible in absolute values:

| Don't read | Read |
|---|---|
| LFB per node | spread = max − min across all 16 |
| LFB | `tip − LFB` |
| blocks per validator | share against 1/10 |
| `mem_available` | container anon memory (`mem_available` read *higher* during the previous shard's collapse) |
| in-flight count | in-flight against the 512 cap |

For reference, shard02 at three validators and a 5 s tick runs 17-24 blocks/min
with `tip − LFB` of 1-2, an LFB spread of at most 3 blocks, production within
0.1% of even, and container anon memory of 750 MB rising to 2.1 GB over three
weeks. This shard runs a 3 s tick, so its block rate will be higher.

A correct node emits **zero** WARN or ERROR. A *joining* node emits around 100
WARN/min and is healthy — it has no history, so it has gapped height maps and
unheld parents.

Cross-architecture genesis is the first real test: the ceremony master builds
the genesis block and validators on the other architecture must approve an
identical hash. If mixed-arch genesis fails, **that is a finding, not a
misconfiguration** — do not spend a day chasing it as a setup error.

## 6. Teardown

```bash
cd infra/testnet01
tofu destroy
```

This is why the state file matters. Without it, teardown becomes picking
resources out of the Console one at a time — which is what the previous shard's
removal was, down to four leftover ingress rules in a shared security list.

## 7. Client access from outside the VCN

Needed only when a client — a load driver, a wallet, an explorer — runs off the
VCN. Two layers must agree, and they are changed separately.

**The security list** carries the two `0.0.0.0/0` rules shown in step 1. A
change there is in-place: the plan must read `1 to change, 0 to destroy` and
name only `oci_core_security_list.testnet`. If it proposes anything to an
instance, stop — a replaced instance loses its TLS identity, and boot's node id
is in every peer's `--bootstrap`.

**The host firewall** is not managed by OpenTofu, because `metadata.user_data`
is an instance attribute and editing cloud-init would put instances in the plan.
Apply it over SSH instead, idempotently:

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

**To revert**, delete the two `0.0.0.0/0` rules from the security list, apply,
then on each host `sudo iptables -D INPUT -p tcp --dport 40401 -j ACCEPT`, the
same for 40403, and `sudo netfilter-persistent save`.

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
