# Local Transform Agent

An offline-first MVP for turning repeated JSON/CSV cleanup into a versioned,
deterministic transformation skill. The runtime has no model or network
dependency; unsupported inputs and DSL operations produce explicit errors so
an orchestrator can fall back.

## Run

Requires Python 3.9 or newer. There are no runtime dependencies.

```sh
python -m transform_agent demo
python -m unittest discover -s tests -v
python -m transform_agent benchmark --records 500 --repetitions 50 --rounds 9
python -m transform_agent benchmark --all-sizes --repetitions 50 --rounds 9
```

The demo transforms synthetic customer records from JSON and CSV, compares
the skill with a deterministic reference baseline, and prints measured
latency and quality. It does not send data anywhere. Measurements are
illustrative and depend on the machine and input size.

The local lifecycle commands use a registry at
`~/.local/share/local-transform-agent/registry.json` by default; override it
with `--registry`:

```sh
python -m transform_agent synthesize --examples examples/pairs.synthetic.json --skill-id customer-cleanup --version 1.0.0 --output customer-cleanup.json --synthetic
python -m transform_agent add-candidate --skill customer-cleanup.json
python -m transform_agent promote --skill-id customer-cleanup --version 1.0.0
python -m transform_agent transform --skill-id customer-cleanup --format json --input records.json
python -m transform_agent quarantine --skill-id customer-cleanup --version 1.0.0
python -m transform_agent rollback --skill-id customer-cleanup --version PREVIOUS_VERSION
```

`synthesize` accepts 2–100 paired JSON examples with matching `input` and
`expected` record arrays. It conservatively infers only supported declarative
operations; ambiguous fields, unsupported conversions, adding/dropping fields,
or rename collisions are rejected. The required `--synthetic` confirmation
prevents accidentally writing real example records into a skill's development
cases. Synthesis creates a candidate file, never activates it; registration,
development tests, measured baseline comparison, and the promotion gate still
apply. The included reference baseline is specific to the synthetic customer
normalization task; a different task needs its own reference adapter before it
can use the same measured promotion gate.

Registry commands use `~/.local/share/local-transform-agent/registry.json` by
default; override it with `--registry`.

`promote` benchmarks only the version's development cases against the local
reference adapter; it refuses promotion when quality regresses or there is no
measured benefit. Rollback can target only a version that was previously
promoted. The acceptance command is separate and does not change registry or
router state.

## Benchmark contract

The benchmark command reports candidate and baseline medians for synthetic
batches of 1, 50, 500, and 1,000 records. A promotion is supported only when:

- development tests are all approved,
- candidate quality is at least baseline quality minus the configured
  tolerance,
- candidate latency or cost is at least 1% lower than baseline,
- the result remains reproducible across repeated alternating benchmark runs.

Benchmark output is operational evidence, not an acceptance suite. Do not use
acceptance-corpus scores or contents to tune synthesis, routing, or repair.

## Design

- `transform_agent/dsl.py` accepts only `rename`, `normalize_text`,
  `cast_number`, `parse_date`, `mapping`, and `validate_range`. It does not use
  `eval`, `exec`, dynamic imports, filesystem access, or network access. Input
  bytes, record count, field count, cell length, operation count, and output
  schema are bounded and checked. The router and development benchmark reuse a
  validated skill snapshot to avoid reparsing the skill definition on every
  record batch.
- `transform_agent/router.py` routes contract-compatible requests to an active
  local skill. A missing skill, contract mismatch, or execution error is routed
  to the deterministic fallback adapter. The caller can inspect the route and
  fallback reason.
- `transform_agent/registry.py` stores skill versions separately from observed
  episodes. Versions record source, contract, development cases, status, and
  metrics. Promotion requires a valid DSL/schema, passing development cases,
  quality no worse than baseline, and a measured latency or cost benefit.
  Skills can be quarantined or rolled back.
- `transform_agent/evaluation.py` provides a read-only acceptance-suite runner.
  Its inputs never update episodes, development examples, registry state, or
  router calibration.

There is no hidden acceptance dataset in this repository: that requires
separately controlled storage and access permissions. Keep a real acceptance
corpus outside the source tree, pass it only to the explicit acceptance
command, and do not use its contents or results to create/repair skills or tune
the router. The command emits aggregate scores only and limits the run to 1,000
cases. `examples/acceptance.external.json` documents the external-corpus contract;
it does not contain or embed the secret dataset.

For a sealed external corpus, pass both the cases and an external manifest:

```sh
python -m transform_agent evaluate-acceptance \
  --cases /secure/location/acceptance.cases.json \
  --manifest /secure/location/acceptance.manifest.json \
  --skill examples/customer_normalizer.v1.json
```

The manifest must set `"immutable": true`, `"feedback_allowed": false`, and a
64-character SHA-256 of the exact cases file. The loader rejects repository-
located cases/manifests, hash mismatches, oversized suites, and malformed
metadata. Evaluation never writes registry, episode, skill, routing, or
calibration state.

## External models and data boundaries

An external-model adapter is an interface stub, disabled by default. It checks
explicit opt-in, a per-run budget ceiling, and a synthetic-only data label; it
does not make provider calls. No credentials, real records, or paid services
are needed. A future provider integration must remain opt-in and enforce those
same checks before transmission.

Gemma 4 E4B is not downloaded or configured here. This MVP does not bundle an
LLM runtime; adding one would require selecting a runtime and confirming the
quantized artifact's current size and local storage/download budget first. The
offline deterministic path is complete without it.

`transform_agent/local_model.py` provides only a configuration and safety
boundary for a future local Gemma runtime. It verifies opt-in, synthetic-only
input, a configured local artifact, and a storage budget. It cannot download
or load a model and remains unusable until a runtime adapter is implemented
and an artifact is supplied locally.

## Local HTTP and production deployment

The server remains loopback-only unless the operator explicitly publishes it.
It requires `TRANSFORM_AGENT_TOKEN` (at least 32 characters), bearer
authentication, `X-Synthetic-Only: true`, and JSON/CSV input:

```sh
export TRANSFORM_AGENT_TOKEN="$(openssl rand -hex 32)"
python -m transform_agent serve --host 127.0.0.1 --port 8787
curl -s http://127.0.0.1:8787/health
TRANSFORM_AGENT_TOKEN="$TRANSFORM_AGENT_TOKEN" python -m transform_agent load-test \
  --url http://127.0.0.1:8787 \
  --skill-id customer-normalizer \
  --requests 100 \
  --concurrency 10
```

The container image runs as a non-root UID, uses a read-only root filesystem,
binds the published port only to loopback, and stores runtime state in tmpfs.
Set the token from the shell and build/run manually; this repository does not
start or restart Docker services:

```sh
docker build -t local-transform-agent .
TRANSFORM_AGENT_TOKEN="$(openssl rand -hex 32)" docker compose up --build
```

For persistent state, copy `.env.example` to `.env`, set a long random token,
and use the named `transform-agent-state` Docker volume. Back up it from a
running container:

```sh
./scripts/backup-transform-agent-state.sh /absolute/backup/directory
docker compose restart
```

## Access from this Mac

The container publishes only `127.0.0.1:8787` on the VPS. Open an SSH tunnel:

```sh
ssh -N -L 8787:127.0.0.1:8787 vps
```

Keep that process running, then use another terminal on the Mac:

```sh
curl -fsS http://127.0.0.1:8787/health
```

For an authenticated synthetic POST, keep the bearer token only in the
`TRANSFORM_AGENT_TOKEN` environment variable and do not paste it into shell
history or source files:

```sh
export TRANSFORM_AGENT_TOKEN="the-token-configured-on-the-vps"
python - <<'PY'
import json
import os
import urllib.request

payload = json.dumps([
    {
        "id": "C-MAC",
        "full_name": " Ada Lovelace ",
        "email": "ADA@EXAMPLE.TEST",
        "joined": "2025-01-02",
        "amount": "12.50",
        "state": "ACTIVE",
    }
])
request = urllib.request.Request(
    "http://127.0.0.1:8787/transform",
    data=json.dumps({
        "payload": payload,
        "format": "json",
        "skill_id": "customer-normalizer",
        "task_id": "mac-access",
    }).encode(),
    headers={
        "Authorization": "Bearer " + os.environ["TRANSFORM_AGENT_TOKEN"],
        "X-Synthetic-Only": "true",
        "Content-Type": "application/json",
    },
    method="POST",
)
print(urllib.request.urlopen(request, timeout=10).read().decode())
PY
```

SQLite persistence and fallback-rate quarantine are implemented in
`transform_agent/storage.py` and `transform_agent/health.py`. The JSON registry
remains the CLI default; production deployments should adapt their process
supervision to the SQLite store and run the watchdog against persisted episode
metadata. No payload content is written by episode logging.

## Limits

This is a narrow record normalizer, not a general agent or model trainer. Skill
synthesis is conservative: it handles one-to-one fields and rejects ambiguous
or unsupported transformations rather than guessing. The fallback is a
deterministic demonstration adapter, not a universal recovery strategy. The
registry is a local MVP store without multi-process locking or tamper
resistance; do not treat it as a production artifact store.
