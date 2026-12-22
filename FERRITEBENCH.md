# Ferrite tasks on this branch

This branch adds problems whose deliverable is a **Ferrite application**: a
Rust crate with one dependency (`ferrite-app`) and a `ferrite.json` manifest,
served locally by the Ferrite CLI. They follow the repository's problem
layout, with the differences described here.

## Problems on this branch

There are **16 Ferrite problems** on this branch (186 checkpoints total): 11 complete
full-arc problems and 5 newer multi-feature problems complete through checkpoint 2.

### Complete problems (11 tasks, 176 checkpoints)

Each carries standalone, non-migrating reference solutions under
`solutions/checkpoint_N/`. Every task was verified locally against `ferrite` 0.1.57
and Rust 1.89.0 (two instances, manual clock, cumulative suites 1..N, zero panics).

| Problem | Checkpoints | Domain |
| --- | --- | --- |
| [`auction_house`](auction_house/) | 14 | Timed auctions, proxy bidding, SSE streams, bulk ops |
| [`booking_calendar`](booking_calendar/) | 15 | Resource scheduling, waitlists, recurring series, closures |
| [`coord_kv`](coord_kv/) | 14 | Versioned KV store, leases, CAS transactions, watches |
| [`job_scheduler`](job_scheduler/) | 20 | Queues, visibility timeouts, retries, dead letters, cron |
| [`ledger_core`](ledger_core/) | 16 | Double-entry ledger, holds, multi-currency, closing |
| [`order_fulfilment`](order_fulfilment/) | 16 | Inventory, reservations, shipments, lots, returns |
| [`relation_authz`](relation_authz/) | 15 | ReBAC tuples, graph checks, namespaces, change feed |
| [`saga_engine`](saga_engine/) | 16 | Multi-step workflows, compensations, forks, schedules |
| [`token_authority`](token_authority/) | 15 | Tokens, scopes, roles, rotation, revocation |
| [`usage_billing`](usage_billing/) | 20 | Metering, subscriptions, rating, invoicing, dunning |
| [`webhook_dispatch`](webhook_dispatch/) | 15 | Endpoints, deliveries, backoff, leases, egress |

### Newer harder problems (5 tasks, checkpoints 1–2 only)

Each has larger checkpoints with interacting rules, an independent Python oracle
model, and upgrade support between checkpoints 1 and 2. Checkpoints 3 and later
are not yet written.

| Problem | Checkpoints | Domain |
| --- | --- | --- |
| [`backup_vault`](backup_vault/) | 2 | Deduplicated backups, CDC chunking, retention, legal holds |
| [`cluster_control`](cluster_control/) | 2 | Container cluster control plane, rolling updates, budgets |
| [`infra_state`](infra_state/) | 2 | Declarative plan/apply, dependency graphs, worker leases |
| [`snapshot_db`](snapshot_db/) | 2 | Transactional MVCC database, indexes, foreign keys |
| [`stream_engine`](stream_engine/) | 2 | Event-time stream processing, windows, retractions, joins |

Paused/unfinished drafts (`chat_backend`, `log_broker`, `collab_text`) are not
included on this branch.

## What is the same

- `config.yaml` with the canary header and one entry per checkpoint.
- One `checkpoint_N.md` specification per checkpoint.
- `tests/conftest.py` plus `tests/test_checkpoint_N.py`. Tests take
  `--entrypoint` and `--checkpoint`, are black-box over HTTP, and use the
  `functionality` and `error` markers. Unmarked tests are core.
- `solutions/checkpoint_N/`: a full reference solution per checkpoint.
- Later checkpoints set `include_prior_tests: true`.

## What is different

| Topic | Ferrite problems |
| --- | --- |
| Deliverable | A project directory (`Cargo.toml`, `ferrite.json`, `rust-toolchain.toml`, `src/`), not a Python file. `entry_file` names the manifest |
| Entrypoint | `ferrite dev --dir <project>`. The fixtures append `--port`, `--fresh`, `--clock-ms`, `--instances`, `--no-reload` and `--json` |
| Toolchain | The `ferrite` CLI and the Rust toolchain it builds with must be on `PATH`. Developed against `ferrite` 0.1.12, last run against 0.1.57 (December 2026), and Rust 1.89.0. Install with `curl -fsSL https://downloads.ferrite.cloud/install.sh \| sh -s -- --no-agents` |
| Vendored SDK | A scaffolded Ferrite project carries the SDK under `vendor/`. Reference solutions do not. The fixtures stage a copy of the project in a temporary directory and add the SDK from the installed CLI when it is missing |
| Build output | The staged copy is what gets built, so nothing is written into the submission or this repository |
| Instances | Every service runs with two instances over one set of state, so state kept in process memory fails tests |
| Time | Tests drive the platform clock through `POST /__forge/clock`. That clock reaches the app only as the `published_ms` of each request. `AppContext::now_ms()` stays on wall time under `ferrite dev`, so specifications define the current time as the request's timestamp |
| Admission gate | `ferrite dev` builds and serves source that `ferrite check` would reject. A core test runs `ferrite check --target upstream` on the project, which also reports SDK names the hosted platform lacks |
| Shutdown | The fixtures start the CLI in its own session and signal the process group. Stopping the CLI alone leaves its app processes running |
| Parallel runs | One project directory serves one app at a time. Do not run a problem's tests with `pytest-xdist` |

## Running a problem's tests

From the repository root, for any `<task>` and checkpoint `N` (tests `1` to `N`
against solution `N`). Include any packages listed under `test_dependencies` in
`<task>/config.yaml` (all tasks use `httpx`; some add packages such as
`websockets` or `cryptography`):

```bash
uv run --no-project --with pytest==9.0.3 --with httpx --with pytest-timeout==2.4.0 \
  pytest -p no:cacheprovider \
  <task>/tests/test_checkpoint_{1..N}.py \
  --entrypoint "ferrite dev --dir <task>/solutions/checkpoint_N" \
  --checkpoint checkpoint_N --timeout=900
```

Task-specific fixture notes (handled automatically by each task's `conftest.py`):

- `token_authority`: writes `ferrite.local.toml` with local test secrets into the
  staged copy.
- `webhook_dispatch` (checkpoint 15): passes `--egress allow` and loopback egress
  flags to `ferrite dev` on a staged manifest copy.

The first start in a session does a cold `cargo build` (about 20 to 40
seconds here). `config.yaml` sets a long `timeout`, which applies to each
test, for that reason.

## Local runtime and hosted Ferrite

A solution that passes every local test can still fail on hosted Ferrite. Two
differences did that to `auction_house`, and neither shows under
`ferrite dev`.

- **The platform's SDK is smaller than the vendored one.** The local
  `ferrite-app` declares names the platform's crate does not, such as
  `crypto::hex_encode` (use `crypto::hex`). The hosted build refuses the
  source. `ferrite check --target upstream` finds most such uses offline, and
  `ferrite check --remote` adds the platform's own verdict. In our case both
  called checkpoint 1 clean, because the call sat inside a `format!`, and only
  the hosted build refused it.
- **Declared `workload` rates are a hard cap.** Past them the platform slows
  the application and then refuses its operations with `capability quota
  exceeded`. The figures in the `ferrite new` templates (5 writes a second)
  are too low for these tests: a store call took about a second and a third of
  the bids failed. The reference solutions declare the rates the CLI fills in
  when `workload` is omitted. The local runtime enforces none of this.

The gateway answers `504` when a reply takes longer than 8 seconds. An
instance that handles one request at a time shares that budget among all the
requests waiting for it.

## Platform behaviour that shapes a solution

Observed while building checkpoints 6 to 14 of `auction_house`.

- **An atomic commit writes at most 64 keys and is guarded by one.** A change
  over several documents needs one key that every writer guards on, or it is
  not serialisable. A larger change has to be staged under new keys and
  switched to, or split into steps that can be resumed.
- **A request can run after a later one.** Requests carry their own
  timestamps, so one stamped before a deadline can be handled after another
  has already acted on the deadline. State has to record that the deadline
  was acted on. Comparing timestamps alone let a late bid win a settled
  auction.
- **Live streams need two queues.** A route of kind `stream` delivers the
  opening request to its own queue. The local runtime relays the
  application's frames only if a queue is bound under the handle `frames`;
  without it they are dropped without an error. Routes match by prefix, so a
  stream cannot sit below a path with a variable part. The caller's headers do
  not reach the application, `Last-Event-ID` included.
- **Work at a set time needs a delayed message.** `publish_at` follows the
  manual clock locally, so tests can check that something happens although
  nobody sends a request. The message can arrive before the commit it belongs
  to is decided.
- **An instance that dies takes its open streams with it.** Clients have to
  reconnect and say where they were.
- **Frames of one connection must come from one instance.** The SDK numbers
  them in each process and the gateway drops numbers it has seen, so a frame
  sent by a second instance is lost without an error. The messages of a
  WebSocket, on the other hand, can be handled by any instance and in another
  order than they were sent.
- **Long requests can starve.** A solution that starts again whenever
  somebody else has committed may not finish while others keep writing. With
  3,000 listings and one steady writer, an early version of the reference
  solutions of `auction_house` answered some filtered listings with a `504`,
  and large changes failed in the same way. Now each attempt reads all the
  documents that the one before has used together with the guard, and a
  request that has lost several races gets a turn that others respect for a
  bounded time. The tests cover it beside steady writers.

## Writing race tests

A defect that only shows when requests race is not caught by racing once.
In `auction_house`, a bug that let two requests with one idempotency key both
take effect appeared in about one racing round in five with two instances.
The race tests therefore repeat independent rounds (`RACE_ROUNDS`). When
adding a race test, run it against a solution that has the defect and check
that it fails.

## Crash testing

`ferrite dev --chaos <seconds>` kills the application's processes at that
interval, and the requests they were handling are delivered again. The test
suite does not use it. For a solution that does more than one commit for a
request it is worth running by hand: send concurrent requests with
idempotency keys, retry each until it is answered, and compare the final
state with the answers. In `auction_house` this shows whether an interrupted
bulk request goes on where it stopped or starts over.

## Running tests against a hosted application

The suite is written for the local runtime, but most of it can run against a
deployed application with a small replacement for `conftest.py` that skips
the tests that set the clock. Such an application keeps its state from one
test file to the next, so a test that opens an account needs a name that no
other file opens.

All fourteen checkpoints of `auction_house` were run this way in December
2026, each as a fresh application with one instance. Account limits can stop
such a run:

- A trial account allows 15 builds, and every deployment is a build.
- An account that has never paid may hold only a limited number of service
  rows (21 when this was run) over all its applications. An application that
  was just withdrawn can still count, and a deployment refused for this
  reason (`UNFUNDED_POOL`) went through a few minutes later.

## Known limits

- **The Harbor converter does not convert these problems.**
  `scripts/scb_to_harbor.py` requires `solutions/checkpoint_1/<entry_file>.py`
  and fails on `auction_house` with
  `entry_file 'ferrite.json' does not exist at .../ferrite.json.py`. Its
  default entry command and its Docker presets are also Python-only. Converting
  a Ferrite problem needs converter support for a non-Python entry, an image
  with Rust and the Ferrite CLI, and an `entrypoint_command` override. None of
  that is done on this branch, so `scripts/check_all_solutions.py` does not
  cover these problems either.
- **The tests need the local runtime.** They drive the platform clock, which
  hosted Ferrite does not offer.
- **Lint and CI.** `pyproject.toml` excludes `solutions/` from ruff, nothing in
  this repository formats or lints the Rust reference solutions, and this branch
  adds no CI workflows.
- **Standalone solutions for the 11 original tasks.** Reference solutions for
  the 11 full-arc tasks start on an empty store (no cross-version migration
  code). They include the standalone redelivery/refusal-idempotency and duplicate
  stream-opening fixes (verified across all checkpoints).
- **Hard-evaluation harness.** Beyond the standard `pytest` suites, the
  self-contained fault-injection, efficiency, failover-pause, upgrade, and
  differential-fuzzing harness lives in [`ferrite_eval/`](ferrite_eval/README.md).
- **Minor specification ambiguities** observed during blind-solver evaluation
  (left unchanged here to keep specs and tests aligned): `ledger_core` cp 6
  `{"convert": 5}` without `currency` field-name precedence; `stream_engine` cp 1
  `{"filter": 1}` field-name precedence; `infra_state` cp 1 backward-clock claim
  after a lease wakeup; `infra_state` cp 2 `object`/`tainted` fields inside
  `step.current`; and `saga_engine` cp 1 raw vs percent-decoded idempotency path.
