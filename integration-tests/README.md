# Integration Tests

HTTP + gRPC integration tests for F1R3FLY nodes, running against Docker-managed node clusters.

Three layers of documentation:
- **This file** — running tests
- [test/docs/ARCHITECTURE.md](test/docs/ARCHITECTURE.md) — framework internals (fixtures, Provider protocol, cleanup, ports, timeouts)
- [test/docs/WRITING_TESTS.md](test/docs/WRITING_TESTS.md) — how to add a test
- [test/docs/INDEX.md](test/docs/INDEX.md) — catalog of all 38 test files

---

## Prerequisites

- **Docker + Docker Compose** (containers managed by the test fixtures)
- **Python 3.10** (see the [main README](../README.md) for pyenv setup)
- **Poetry** (Python dependency manager)
- **Memory (Docker allocation)** — 4 GB for a 3-validator shard; less for the 2-validator light shard

```bash
# From the repo root
poetry install --with integration
```

---

## Quick start

```bash
# Run one fast test (brings up a shard, takes ~90s first time)
poetry run pytest integration-tests/test/tests/shared/test_wallets.py::test_validator1_pay_validator2 -v

# Run all shared-shard tests (reuses the session shard)
poetry run pytest integration-tests/test/tests/shared/

# Run everything
poetry run pytest
```

`poetry run pytest` is the canonical way to run tests. `shardctl test` is a convenience wrapper — see below.

---

## Running tests

### Sequential

```bash
# All tests
poetry run pytest

# By directory
poetry run pytest integration-tests/test/tests/shared/       # 69 tests, one shard
poetry run pytest integration-tests/test/tests/custom/        # 48 tests, one shard per test
poetry run pytest integration-tests/test/tests/standalone/    # 14 tests, standalone nodes

# Single file
poetry run pytest integration-tests/test/tests/shared/test_deployment.py -v -s

# Single test
poetry run pytest integration-tests/test/tests/shared/test_wallets.py::test_validator1_pay_validator2

# Stop on first failure, preserving only the failing shard for post-mortem
poetry run pytest integration-tests/test/tests/shared/ -x -v -s --keep-on-failure
```

### Parallel

pytest-xdist with `--dist=loadgroup` respects the `xdist_group` markers so session-scoped fixtures don't collide:

```bash
# Auto-detect worker count
poetry run pytest -n auto --dist=loadgroup \
  integration-tests/test/tests/shared/ \
  integration-tests/test/tests/custom/ \
  integration-tests/test/tests/standalone/ \
  --monitor

# Conservative — 3 workers (one per directory)
poetry run pytest -n 3 --dist=loadgroup \
  integration-tests/test/tests/shared/ \
  integration-tests/test/tests/custom/ \
  integration-tests/test/tests/standalone/
```

How it works:
- **Shared** tests (all marked `xdist_group("shared")`) run on one worker sequentially — they share a session-scoped shard
- **Custom** tests (`xdist_group("custom")`) run on one worker (can be parallelized further later)
- **Standalone** tests have no xdist group — each test runs on its own worker, fully parallel

Each worker gets a non-overlapping host port range automatically. No coordination needed.

---

## Flags

| Flag | Effect |
|---|---|
| `--provider={docker,subprocess,remote}` | Infrastructure backend. `docker` (default) spawns nodes as containers using the `F1R3FLY_NODE_IMAGE` tag; `subprocess` spawns the locally-built node binary directly on the host. Set `F1R3FLY_NODE_BINARY=/abs/path/to/target/release/node` to override the default lookup at `services/f1r3node-rust/target/release/node`; a shard with deploy queues (`test_load`, `test_capacity`) also runs the `deploy-queue` binary, overridden the same way with `F1R3FLY_DEPLOY_QUEUE_BINARY`. **`F1R3FLY_NODE_BINARY` is ignored under the Docker provider** — to exercise a feature-branch binary, pass `--provider=subprocess`. `remote` adopts an existing shard; see [Running against an existing shard](#running-against-an-existing-shard). |
| `--inventory <path>` | The existing shard's inventory, for `--provider=remote` only. |
| `--instafail` | Print each test's traceback the moment it errors or fails, instead of buffering until session end. Strongly recommended under `-n auto` (xdist) — without it, a session-fixture failure on the `@shared` worker can hide behind 30+ identical ERROR markers for the duration of the run. Provided by `pytest-instafail`. |
| `--maxfail=N` | Abort the session after N total failures/errors. Pair with `--instafail` for diagnostic runs. Useful as a "storm-stop" against fixture-failure cascades — e.g. `--maxfail=10` aborts a runaway session in ~10s instead of grinding through every dependent test. |
| `--keep-running` | Start shard, run tests, **don't tear down** after. Prints the session ID for reuse. Keeps *every* shard — on a multi-test suite this accumulates shards and stresses the host. |
| `--keep-on-failure` | Tear down shards for **passing** tests, but **preserve the shard of a failing test** for inspection. The clean-on-the-happy-path counterpart to `--keep-running`: it avoids the host-load accumulation that itself causes flakiness, so it's the right choice for debugging a flake-under-load. Designed to pair with `-x` (the run stops at the first failure, leaving exactly that one shard up). Run `shardctl test-reset` to clean up the preserved shard. Honored by both providers. |
| `--skip-setup --session-id <id>` | Adopt a shard from a previous `--keep-running` run. Skip bring-up (~2s vs ~60s fresh). |
| `--monitor` | Sample Docker resource usage (peak memory, CPU) across all framework containers. Report embedded in `report.json`. (Docker provider only.) |
| `--timeout-scale <f>` | Multiplier for every derived timeout. Use `1.5`–`2.0` on slow CI runners. |
| `--readonly-history-blocks <n>` | Blocks of history built before the observer attaches in the readonly catch-up regression (default 40). Raise it to make catch-up deeper; each block costs one propose round trip. |
| `--protocol-version <n>` | Casper protocol version the session's nodes run (default: `$F1R3FLY_PROTOCOL_VERSION`, else the version `conf/rust.conf` sets, which is 1). Another version runs the nodes from per-session copies of `conf/rust.conf` and `conf/standalone-dev.conf` with `protocol-version` changed. A protocol 7 copy also sets `allow-pending-protocol = true`; see [Protocol 7 suite](#protocol-7-suite). Every node must report the version when it starts, or the test fails. Tests written for another protocol are deselected, not skipped; see [Protocol 7 suite](#protocol-7-suite). |

---

## Protocol 7 suite

The shared suite (`test/full-suite.txt`) runs at protocol 1 and assumes the legacy executor. Tests written for protocol 7 carry `@pytest.mark.protocol_version(7)`, live in `test/tests/protocol7/` and are listed in `test/protocol-7-suite.txt`. Run them against a node that supports protocol 7 (f1r3node-rust `ca-canary` after PR #1118):

```bash
F1R3FLY_NODE_BINARY=/path/to/protocol-7/node \
  poetry run pytest $(cat integration-tests/test/protocol-7-suite.txt) \
  --protocol-version 7 --provider=subprocess
```

### Activation states

The node's protocol 7 activation row (`PROTOCOL_V7_ACTIVATION` in f1r3node-rust) has three states:

| State | Default genesis protocol | Protocol 7 genesis | Startup warning |
|-------|--------------------------|--------------------|-----------------|
| Pending | 1 | Needs `casper.genesis-block-data.allow-pending-protocol = true` | "awaits FIP approval" |
| Testing | 7 | No opt-in needed | "awaits FIP approval" |
| Approved | 7 | No opt-in needed | None |

The node checks the opt-in only on a node that creates or approves a genesis (ceremony master or genesis validator). Without it, a Pending build refuses to start a protocol 7 genesis. ca-canary builds use Testing.

With `--protocol-version 7`, each per-session config copy sets `protocol-version = 7` and `allow-pending-protocol = true` inside `genesis-block-data`, so the suite runs against Pending, Testing and Approved builds. A node that does not know the key ignores it. The harness reads the copy as HOCON and requires `casper.genesis-block-data.protocol-version = 7` and `casper.genesis-block-data.allow-pending-protocol = true`. A config that sets the key at that path to another value stops the session with an error. A base config already at protocol 7 without the key also gets a copy. The committed configs stay at protocol 1 and do not set the key.

At the end of a protocol 7 session, the summary shows which nodes logged the "awaits FIP approval" warning, which nodes did not, and which node logs the harness could not read. A missing warning does not fail a test: an Approved build, an older build, or a plain joiner logs no warning. Under xdist, the workers start the nodes and the controller prints the summary, so the summary is empty.

The copies live in a temporary `f1r3fly-protocol-<N>-*` directory, removed when the session exits. A node that reports another version fails at startup with a message that names it, so a wrong build never passes. A shard adopted with `--skip-setup` is checked the same way. CI runs it with the manual `Protocol 7 suite` workflow (`.github/workflows/protocol-7.yml`), given a protocol 7 image.

### Protocol 7 soak workloads

A protocol 7 soak uses two workloads:

| Workload | File | Run with |
|----------|------|----------|
| Preflight | `integration-tests/test/protocol-7-suite.txt` | `--protocol-version 7` |
| Capacity escalation | `integration-tests/test/tests/custom/test_capacity.py` | `--protocol-version 7` and the same `CAPACITY_*` settings as at protocol 1 |

`test_capacity.py` carries `@pytest.mark.protocol_version(1, 7)`, so it runs at protocol 1 and at protocol 7. The capacity shard puts a deploy queue in front of each validator. Use a `deploy-queue` from the same build as the node (`F1R3FLY_DEPLOY_QUEUE_BINARY` for the subprocess provider). An older queue drops the node's protocol version from its status, and the startup check then fails.

At protocol 7, a capacity run needs a node and a `deploy-queue` from f1r3node-rust commit `c994e9609d` or later. An older protocol 7 build has a known node-side deploy status defect at protocol 7, tracked privately, and `getDataAtName` returns no data for its protocol 7 blocks, so the run's setup does not complete.

At protocol 7, a block does not execute its own deploys: a later block applies them. The capacity run therefore reads each finalized deploy's result at the reading node's last finalized block, and reads it again until the result appears. It takes each deploy's cost and outcome from `GET /api/deploy/offered/{deploy_id}/receipt`. Transfers use the native wallet `rho:rev:wallet`, because the protocol 7 system vault contract has no transfer method.

---

## Image selection

Every provider-created node reads `F1R3FLY_NODE_IMAGE` (env var, single source of truth):

```bash
# Explicit env var
F1R3FLY_NODE_IMAGE=f1r3flyindustries/f1r3fly-rust:dev poetry run pytest ...

# Via shardctl shortcuts (all set F1R3FLY_NODE_IMAGE internally)
poetry run shardctl test --rust   # f1r3flyindustries/f1r3fly-rust:latest
poetry run shardctl test --image myrepo/custom:tag
```

Default (no flags, no env): `f1r3flyindustries/f1r3fly-rust:latest`.

---

## Iterative debugging workflow

When you're iterating on a single test and want to skip the ~60s shard bring-up cost:

```bash
# 1. First run — bring up shard, run test, leave shard alive
poetry run shardctl test --keep-running test_wallets
# Output will include:
#   WARNING  conftest:xx Session a3f7b2c1 started with --keep-running.
#            To reuse this shard: `pytest --skip-setup --session-id a3f7b2c1`

# 2. Subsequent runs — reuse the shard, test runs in ~2s
poetry run shardctl test --skip-setup --session-id a3f7b2c1 test_wallets

# 3. Done iterating — wipe everything
poetry run shardctl test-reset
```

`shardctl test-reset` force-removes every framework container/network/volume — including containers kept alive by `--keep-running` and stale state from crashed sessions.

---

## Running against an existing shard

`--provider=remote` points the harness at a shard it did not start, such as a
long-lived testnet. It reaches the nodes over the network only: it never
starts, stops, restarts or removes a node, and it cannot read node logs.

```bash
poetry run pytest integration-tests/test/tests/custom/test_load.py \
  --provider=remote --inventory path/to/inventory.yml \
  --skip-setup --session-id <inventory shard>
```

The inventory (format in `test/infra/inventory.py`) lists each node's name,
role (`boot`, `validator` or `readonly`) and address, and the funded deployer
accounts that sign the load. Key files must be readable by their owner only.
Before any test runs, every node must answer `/api/status` on the inventory's
`network_id`.

- Only tests marked `remote_shard` run; every other test is skipped, because
  it would build, restart, bond on or otherwise change the shard. Today those
  are `test_load` and `test_capacity`, which sign with the inventory's
  deployers, each deployer submitting to one validator.
- The harness needs each node's gRPC (`port_base + 1`, default 40401) and
  HTTP (`port_base + 3`, default 40403) ports reachable from where it runs.
- The post-test forbidden-pattern log scan does not run; scan the node logs
  on their hosts.
- `LOAD_TEST_SUSTAINED_RATE` and `LOAD_TEST_SUSTAINED_DURATION` set
  `test_load`'s sustained step's rate and length.

---

## Cleanup

Test fixtures clean up after themselves on normal exit via four layers (fixture teardown, `atexit`, session hooks, next-session stale scan — see ARCHITECTURE.md § 4). In practice you'll rarely need to clean up manually.

When you do need manual cleanup (after a crashed run or when you're done with `--keep-running`):

```bash
poetry run shardctl test-reset
```

This force-removes every Docker resource matching `rnode.test.*` / `f1r3fly-test-*` / `test-*` AND every subprocess node + session data dir under `integration-tests/.subprocess-data/`. Aggressive — it will clobber a `--keep-running` shard you forgot about. Safe on CI (each job runs in an isolated VM) and on local dev (you almost never have two framework shards running simultaneously).

When two agents share the repo and you must not disturb the other's session, scope the cleanup with `--session-id`:

```bash
poetry run shardctl test-reset --session-id <hex-id>
```

The session ID is the one printed by `--keep-running` (and recorded in subprocess-data dir names / Docker container names). Containers, networks, volumes, processes, and data dirs whose names don't match that ID are left untouched. Idempotent — running it for an unknown ID is a no-op.

---

## What's next?

- **Writing a test?** → [test/docs/WRITING_TESTS.md](test/docs/WRITING_TESTS.md) (recipes for shared/custom/standalone)
- **Understanding the framework?** → [test/docs/ARCHITECTURE.md](test/docs/ARCHITECTURE.md) (fixtures, Provider protocol, cleanup, ports, timeouts)
- **Looking for a specific test?** → [test/docs/INDEX.md](test/docs/INDEX.md) (all 38 files, one-line summaries, links)
- **Adding a new backend (K8s, local processes)?** → [test/docs/ARCHITECTURE.md § 9](test/docs/ARCHITECTURE.md#9-how-to-add-a-new-provider)
