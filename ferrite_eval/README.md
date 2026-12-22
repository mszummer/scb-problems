# `ferrite_eval`: Self-Contained Hard-Evaluation Harness

This directory packages the evaluation harness, task adapters, disclosure texts
(`quality.md`, `upgrade.md`, `upgrade_N.md`), reference baselines, and spec
generator for the 16 Ferrite-application benchmarks in this repository.

## Setup

Install Rust `1.89.0`, the Ferrite CLI, `uv`, and cache the vendored SDK under
`/tmp/sdk/vendor`:

```bash
bash ferrite_eval/setup.sh
```

If `/tmp/sdk/vendor` is absent (for example, on a fresh host), `serve.py`
automatically scaffolds the SDK via `ferrite new hello sdkseed` into a temporary
directory. You can also override the cache path with `FERRITE_SDK_VENDOR`.

## Generating Solver Specifications

To assemble clean cumulative specifications (canary stripped, entrypoint filled
in, upgrade/quality sections and baseline tables appended):

```bash
uv run --no-project --with httpx python -B \
  ferrite_eval/specs.py <task> <last_checkpoint> <output_dir>
```

Tasks with checked-in `baseline/*.json` and `quality.md`: `backup_vault` (1–2),
`booking_calendar` (1), `cluster_control` (1–2), `infra_state` (1–2),
`ledger_core` (1–6), `snapshot_db` (1–2), and `stream_engine` (1–2).

## Running Cumulative `pytest` Only

From the repository root:

```bash
bash ferrite_eval/score.sh <task> <checkpoint> <app_dir>
```

## Running the Full Hard-Evaluation Harness

From the repository root (`SOLUTIONS` is a path pattern whose `{}` is replaced
by the checkpoint number for multi-checkpoint upgrade checks):

```bash
uv run --no-project --with httpx python -B \
  ferrite_eval/harness/evaluate.py <task> <checkpoint> '<solutions_dir>/checkpoint_{}' \
  [PART ...] [--baseline ferrite_eval/<task>/baseline/<checkpoint>.json] [--json out.json]
```

Weighted parts (v2 scoring): `tests` (0.30), `differential` (0.15), `faults`
(0.10), `refusals` (0.05), `restart` (0.09), `killed` (0.03), `beside` (0.03),
`efficiency` (0.15), `pause` (0.10). Diagnostic (unweighted, run by name):
`speed`, `lost`, `frozen`, `killed_early`.

Example against the repository's own reference solution:

```bash
uv run --no-project --with httpx python -B \
  ferrite_eval/harness/evaluate.py backup_vault 2 'backup_vault/solutions/checkpoint_{}' \
  tests differential faults refusals restart killed beside
```

## Notes & Known Limits

- Run timed parts (`efficiency`, `pause`, `speed`) alone on the machine and
  compare against baselines measured on the same hardware.
- Set `HARNESS_PORT` (default `18970`; `differential` also uses `+1`) if running
  two untimed evaluations concurrently.
- `harness/proxy.py` `CHANGES` currently omits `b.put` and `b.delete`, so
  `faults` and `lost` do not drop replies to raw Object Storage (Blob) calls
  (relevant to `backup_vault`).
- The 11 full-arc original tasks in this repository carry standalone
  (non-migrating) reference solutions; their upgrade checks (`restart`, `killed`,
  `beside`) apply to solutions that implement the `upgrade*.md` contracts.
