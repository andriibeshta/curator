# Curator

<p align="center">
  <img src="assets/curator-banner.jpeg" alt="Curator — an editor and scheduler for deep AI research" width="100%">
</p>

A topic goes in, one cited paper comes out. Curator plans what is worth researching, runs those
questions through [Local Deep Research](https://github.com/LearningCircuit/local-deep-research)
(LDR), rejects unusable reports, optionally grades each one, and writes a single paper from what
survived.

It is an **editor and scheduler, not a search engine**: LDR does the searching, an optional
[Grader](https://github.com/andriibeshta/grader) does the scoring, and Curator decides what
deserves a question, what counts as evidence, and how the pieces fit into one argument.

```
topic
  -> scope     1-2 landscape probes: which sub-literatures exist, how big is this?
  -> plan      themes -> questions, depth per question, size estimate   [approval gate]
  -> research  N LDR runs, usability-checked, graded, retried once on failure
  -> themes    one written section per theme, citations preserved
  -> merge     executive summary, cross-theme synthesis, conflicts, open questions
  -> publish   versioned markdown paper + evidence appendix
```

**Status:** 0.3.11 — Docker-first, bearer-token API, 127 network-free tests, CI on every push.
LDR and one OpenAI-compatible LLM endpoint are required; the grader is optional — without it
papers ship with `grade n/a`.

[Quick start](#quick-start) · [Usage](#usage) · [HTTP API](#http-api) ·
[Configuration](#configuration) · [Deployment](#deployment) · [How it works](#how-it-works) ·
[Storage](#storage) · [Performance](#performance-and-reliability) · [Tests](#tests) ·
[Security](#security) · [Limitations](#known-limitations)

## Quick start

You need Docker with Compose v2, a reachable LDR instance with its login, and an OpenRouter API
key. Any OpenAI-compatible endpoint works, but the shipped defaults are OpenRouter models.

```bash
git clone https://github.com/andriibeshta/curator.git
cd curator
cp .env.example .env
$EDITOR .env            # set CURATOR_API_TOKEN, CURATOR_LLM_API_KEY, LDR_USER, LDR_PASS
mkdir -p state            # must be writable by the container user
# If your user is not UID/GID 1000:
# export CURATOR_UID=$(id -u) CURATOR_GID=$(id -g)
docker build -t curator:latest .
docker compose up -d
```

The build tags the image `curator:latest`, which is what the production compose expects.
`.env.example` already points at OpenRouter with the planner and synthesis models set. Replace
the `change-me` token with `openssl rand -hex 24`. If LDR runs in a container rather than on this host, set
`LDR_BASE` to its reachable address.

Verify the wiring — `/v1/llm/providers` resolves the LDR session and the model endpoint:

```bash
curl -fsS http://127.0.0.1:9132/health/ready

TOKEN=$(grep ^CURATOR_API_TOKEN= .env | cut -d= -f2-)
curl -sS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:9132/v1/llm/providers
```

A `200` with `"key_set": true` under `openrouter` means planning, synthesis and research are
connected. Then run the first project — research starts only after you approve the plan:

```bash
export CURATOR_URL=http://127.0.0.1:9132
export CURATOR_API_TOKEN="$TOKEN"

./scripts/client.py create "Ceph versus MinIO for a small object store"
./scripts/client.py wait prj_…          # scoping -> awaiting_approval
./scripts/client.py status prj_…        # review themes, questions and estimate
./scripts/client.py approve prj_…
./scripts/client.py wait prj_…          # researching -> synthesizing -> done
./scripts/client.py paper prj_… --out paper.md
```

The annotated compose, optional settings and prebuilt-image path are in
[Deployment](#deployment).

## Usage

`scripts/client.py` is the reference client; it reads `CURATOR_URL` (default
`http://127.0.0.1:9132`) and `CURATOR_API_TOKEN`.

| Command | What it does |
|---|---|
| `create "topic"` | create a project and start scoping immediately |
| `wait prj_…` | block until the next state change |
| `status prj_…` | status, stage, plan, estimate, progress, pinned models |
| `approve prj_…` | approve the plan and start research |
| `paper prj_… --out paper.md` | write the current version to disk |
| `extend prj_… "instruction"` | revise the plan and produce `v2`; only the delta is researched |
| `research prj_…` | explicitly requeue gaps/failed questions (ignores the automatic retry budget) |
| `synthesize prj_…` | rebuild the paper from current evidence |
| `cancel prj_…` | stop an active project |
| `list` | list projects |

### Model selection

Three legs can be pinned per project, and the same flags are accepted by `create`, `extend`,
`research` and `synthesize`:

- **`research`** — the model LDR uses to write each report. Any provider/model pair LDR knows,
  including local endpoints.
- **`synth`** — the model this service uses for theme sections and the merge.
- **`planner`** — optional; keeps its own model and inherits the synth endpoint when the synth
  provider is changed, unless set explicitly.

```bash
./scripts/client.py create "topic" \
  --research-provider deepseek --research-model deepseek-v4-flash \
  --synth-provider openrouter --synth-model deepseek/deepseek-v4.1-flash-1017
```

The selection is stored on the project, applied to every stage, echoed by
`GET /v1/projects/{id}`, and can be re-pinned on follow-up actions. Omit it to inherit the
deployment defaults. `GET /v1/llm/providers` lists what resolves. Local providers are
reachability-checked at request time, so a powered-off model host returns `400` instead of
queueing a job that can only hang.

Commands are pipe-friendly (`status prj_… | head -1`). The client restores `SIGPIPE` to default
so an early-closing reader exits silently instead of raising `BrokenPipeError`.

### Agent skill

`skills/curator/` ships a portable caller protocol and a standard-library-only client. It covers
the create → wait → approve → wait → paper loop, model selection and failure handling without
requiring this repository or third-party packages. Copy that directory into your agent's skills
library, or use the repository as a skill source.

## HTTP API

Bearer `CURATOR_API_TOKEN` on every route except `/health/live` and `/health/ready`.

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/projects` | `{topic, format?, llm?}` → project + scope job |
| `GET` | `/v1/projects` | list projects |
| `GET` | `/v1/projects/{id}` | status, stage, plan, estimate, progress, pinned models |
| `GET` | `/v1/projects/{id}/wait?timeout=240&after=…` | long-poll until something changes |
| `POST` | `/v1/projects/{id}/approve` | approve the plan, start research |
| `POST` | `/v1/projects/{id}/extend` | `{instruction}` → add/deepen/retire questions |
| `POST` | `/v1/projects/{id}/research` | explicitly requeue gaps/failed questions |
| `POST` | `/v1/projects/{id}/synthesize` | rebuild the paper from current evidence |
| `POST` | `/v1/projects/{id}/cancel` | stop the project |
| `GET` | `/v1/projects/{id}/paper?version=N` | markdown, metadata and path |
| `GET` | `/v1/projects/{id}/questions` | questions and runs (debug) |
| `GET` | `/v1/formats` | available output formats |
| `GET` | `/v1/llm/providers` | resolved provider defaults and key presence |
| `GET` | `/health/live`, `/health/ready` | liveness, DB + worker health |

Project status: `new → scoping → planning → awaiting_approval → researching → synthesizing →
done | partial | failed | cancelled`.

| Action | Allowed from | Anything else |
|---|---|---|
| `approve` | `awaiting_approval` | `409` |
| `extend`, `synthesize` | `done`, `partial`, `failed` | `409` while a job is active or in another state |
| `research` | `partial`, `failed` | `409` |
| `cancel` | any non-terminal state | `409` when already terminal |

```bash
TOKEN=$(grep ^CURATOR_API_TOKEN= .env | cut -d= -f2-)
API=http://127.0.0.1:9132

curl -s -X POST $API/v1/projects -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"topic":"Ceph versus MinIO for a small self-hosted object store"}'
```

## Configuration

Everything is environment-driven; there are no host-specific defaults. `.env` is read by
Compose, and an exported shell variable overrides `.env` during interpolation — run Compose in a
clean shell if you export `CURATOR_*` or `LDR_*` globally.

### Required

| Variable | Default | Meaning |
|---|---|---|
| `CURATOR_API_TOKEN` | — | bearer token; **required** for a non-loopback bind |
| `CURATOR_LLM_PROVIDER` | `deepseek` | provider name that `CURATOR_LLM_BASE` represents |
| `CURATOR_LLM_BASE` | — | OpenAI-compatible base URL |
| `CURATOR_LLM_API_KEY` | — | key for that endpoint (`DEEPSEEK_*` accepted as aliases) |
| `CURATOR_PLANNER_MODEL` | — | model for scoping, planning and extension |
| `CURATOR_SYNTH_MODEL` | — | model for theme sections and the merge |
| `LDR_BASE` | `http://127.0.0.1:5000` | LDR instance; compose defaults to `host.docker.internal` |
| `LDR_USER` / `LDR_PASS` | — | LDR credentials |

### Optional

| Variable | Default | Meaning |
|---|---|---|
| `CURATOR_DATA_DIR` | `./data` | SQLite database and per-project files |
| `CURATOR_HOST` / `CURATOR_PORT` | `127.0.0.1` / `9132` | listen address and port |
| `CURATOR_LLM_PROVIDER_CHAIN` | — | ordered provider chain for that vendor, primary first; also the whitelist |
| `CURATOR_RESEARCH_PROVIDER` / `_MODEL` | — | deployment-wide default for the LDR model |
| `GRADER_BASE` / `GRADER_TOKEN` | `http://127.0.0.1:9131` / — | optional grader service |
| `CURATOR_GRADER_TOKEN_FILE` | — | read the grader token from a file instead of `GRADER_TOKEN` |
| `LDR_COOKIE_FILE` | `~/.ldr_cookies` | LDR session cookie cache |
| `CURATOR_MAX_THEMES` | `6` | planner cap |
| `CURATOR_MAX_QUESTIONS` | `12` | questions per run |
| `CURATOR_MAX_DEEP` | `4` | cap on expensive `deep` questions |
| `CURATOR_GRADE_THRESHOLD` | `5.0` | below this: retry once, then flag |
| `CURATOR_RETRY_ON_LOW_GRADE` | `1` | retries per question |
| `CURATOR_RUN_TIMEOUT_MIN` | `60` | a research run older than this is terminated and retried |
| `CURATOR_PROBE_TIMEOUT_MIN` | `8` | scoping probe budget; expired probes are recorded |
| `CURATOR_JOB_ATTEMPTS` | `2` | job retry budget |
| `CURATOR_WORKER_THREADS` | `1` | worker threads |

### Compose-only

These are read by the compose files, not by the service:

| Variable | Default | Meaning |
|---|---|---|
| `CURATOR_IMAGE` | `latest` | image tag used by `docker-compose.yml` |
| `CURATOR_BIND_IP` / `CURATOR_PUBLISH_PORT` | `127.0.0.1` / `9132` | published interface and port |
| `CURATOR_UID` / `CURATOR_GID` | `1000` / `1000` | container user; must own `./state` |
| `CURATOR_SHARED_NETWORK` | — | attach to an existing Docker network |

## Deployment

The repository's `docker-compose.yml` is the production stack: read-only root, dropped
capabilities, healthcheck, log rotation, restart policy and configurable bind address. This
annotated file is the same service with only the runtime essentials active and every optional
setting visible — copy it over `docker-compose.yml` in the repository root if you prefer the
lean version.

```yaml
name: curator

services:
  curator:
    build: .
    image: curator:0.3.11
    env_file: .env
    environment:
      # --- required: service ---
      CURATOR_DATA_DIR: /data
      CURATOR_HOST: 0.0.0.0
      CURATOR_API_TOKEN: ${CURATOR_API_TOKEN:?set CURATOR_API_TOKEN in .env}

      # --- required: OpenRouter ---
      CURATOR_LLM_PROVIDER: openrouter
      CURATOR_LLM_BASE: https://openrouter.ai/api/v1
      CURATOR_LLM_API_KEY: ${CURATOR_LLM_API_KEY:?set CURATOR_LLM_API_KEY to your OpenRouter key in .env}
      CURATOR_PLANNER_MODEL: ${CURATOR_PLANNER_MODEL:-anthropic/claude-haiku-5.5}
      CURATOR_SYNTH_MODEL: ${CURATOR_SYNTH_MODEL:-deepseek/deepseek-v4.1-flash-1017}

      # --- required: LDR ---
      LDR_BASE: ${LDR_BASE:-http://host.docker.internal:5000}
      LDR_USER: ${LDR_USER:?set LDR_USER in .env}
      LDR_PASS: ${LDR_PASS:?set LDR_PASS in .env}

      # --- optional: provider routing ---
      # Ordered fallback tiers, primary first; also the whitelist.
      # CURATOR_LLM_PROVIDER_CHAIN: deepseek,pearl-research

      # --- optional: default research model (a per-project llm block overrides it) ---
      # CURATOR_RESEARCH_PROVIDER: deepseek
      # CURATOR_RESEARCH_MODEL: deepseek-v4-flash

      # --- optional: grading (without a grader, papers ship ungraded) ---
      # GRADER_BASE: http://host.docker.internal:9131  # grader service URL
      # GRADER_TOKEN: ...                              # grader bearer token
      # CURATOR_GRADER_TOKEN_FILE: /data/grader_token   # or read it from a file
      # CURATOR_GRADE_THRESHOLD: 5.0                    # below this: retry once, then flag
      # CURATOR_RETRY_ON_LOW_GRADE: 1                   # retries per question

      # --- optional: size, timeouts, workers ---
      # CURATOR_MAX_THEMES: 6                           # themes per paper
      # CURATOR_MAX_QUESTIONS: 12                       # questions per run
      # CURATOR_MAX_DEEP: 4                             # cap on expensive depth
      # CURATOR_RUN_TIMEOUT_MIN: 60                     # kill a hung research run
      # CURATOR_PROBE_TIMEOUT_MIN: 8                    # scoping probe budget
      # CURATOR_JOB_ATTEMPTS: 2                         # job retry budget
      # CURATOR_WORKER_THREADS: 1                       # worker threads

      # --- optional: paths ---
      # CURATOR_PORT: 9132                              # keep the ports mapping in sync
      # LDR_COOKIE_FILE: /data/ldr_cookies              # persist the LDR session across restarts
    extra_hosts:
      - "host.docker.internal:host-gateway"
    ports:
      # Replace with "${CURATOR_BIND_IP:-127.0.0.1}:${CURATOR_PUBLISH_PORT:-9132}:9132"
      # to choose the host interface and port.
      - "9132:9132"
    volumes:
      - "./state:/data"
```

The matching `.env` needs four values; replace the three placeholders:

```bash
cat > .env <<EOF
CURATOR_API_TOKEN=$(openssl rand -hex 24)
CURATOR_LLM_API_KEY=sk-or-...
LDR_USER=curator
LDR_PASS=...
EOF
chmod 600 .env
```

If LDR runs in another container or host, add its reachable address, e.g.
`echo 'LDR_BASE=http://local-deep-research:5000' >> .env`.

To run a prebuilt image instead of building, delete `build: .`, load the tarball that
`deploy.sh` produces (`docker load -i curator-0.3.11.tar.gz`), then `docker compose up -d`.

### Deploying to another host

```bash
CURATOR_COMPOSE_FILES="-f docker-compose.yml -f docker-compose.shared-network.yml" \
  ./deploy.sh user@host /srv/curator
```

`deploy.sh` builds the image locally, ships it as a tarball, loads it on the host and restarts
the stack. It also pins `CURATOR_IMAGE` in the remote `.env`, so a later `docker compose up`
uses the same release instead of falling back to `latest`. The shared-network overlay joins an
existing Docker network, so a containerised LDR and grader are reachable by service name. Prove
the artifact rather than the exit code:

```bash
docker exec curator cat /app/VERSION
curl -fsS http://127.0.0.1:9132/health/ready
```

Day-to-day operations:

```bash
docker compose ps
docker logs --tail=100 -f curator
docker compose restart curator
```

### Without Docker

The service also runs directly from the source tree; SQLite and the project files land under
`CURATOR_DATA_DIR`:

```bash
python3 -m pip install -r requirements.txt
set -a; . ./.env; set +a                       # export the compose variables
export CURATOR_DATA_DIR=./data PYTHONPATH=.
export LDR_BASE=http://127.0.0.1:5000          # if LDR runs on this host
python3 -m curator.cli run "your topic" --auto-approve   # whole pipeline in-process
```

## How it works

- **Scoping decides the size.** One or two cheap landscape probes; themes come from distinct
  sub-literatures, not a fixed template. A scope that exceeds one paper is narrowed
  automatically and the cut themes are listed as deferred.
- **`completed` is not a paper.** Every LDR report passes a usability gate: failure pages,
  fewer than 80 words, a bare source dump, or zero sources never reach synthesis.
- **Evidence is never silently lost.** A failed retry falls back to an earlier usable report,
  including one superseded by a low-grade rerun; a question that truly fails twice becomes a
  visible gap and the paper is marked `partial`.
- **Grades are editorial, not factual.** They gate retries and appear in the appendix; the merge
  pass names conflicts instead of averaging them away.
- **Papers are versioned and extendable.** An extension researches only the delta, reuses theme
  sections whose evidence is unchanged, and produces `v2`. The active plan is rebuilt from the
  normalized database rows, and its estimate follows the effective research provider.
- **Publication is job-idempotent.** Each synthesis job records its paper under a unique
  `papers.job_id`. The paper row and project version commit together; `paper.meta.json` and
  `paper.md` are written afterwards and repaired on replay instead of publishing another version.
- **Resumable by construction.** Restarts re-queue stale jobs and adopt recorded open research
  runs, so a question with an open run is not submitted again. External calls made before a
  durable checkpoint are at-least-once and may repeat; they are not exactly-once.

## Storage

```
$CURATOR_DATA_DIR/
  curator.db                    SQLite: projects, themes, questions, runs, jobs, papers
  projects/<project_id>/
    reports/<qid>.a<attempt>.md|json    every LDR report, kept for audit
    sections/<theme_id>.md              theme drafts
    paper.md                            latest version
    paper.vN.md                         every version
    paper.meta.json                     words, references, unreachable URLs
```

Reports, papers, failed attempts and cancelled projects are never deleted — every attempt stays
queryable. Theme and question rows are replaced when the plan is first built; extensions add to
them, and `paper.vN.md` keeps every published version.

## Performance and reliability

Measured on an earlier deployment; treat these as scale, not promises:

| Path | Measured |
|---|---|
| Scoping probe, hosted flash | ~30–40 s |
| Scoping probe, reasoning model | ~180 s |
| One research question, hosted | minutes |
| One research question, 27B local | median **6.9 h** (24 runs, p90 13.3 h) |
| Median report size | ~1,200 words |

The plan includes an estimate (`basis: hosted model` or `local model`) before research starts.

- **One project at a time.** LDR's concurrency is the bottleneck; a second project would contend
  for the same model. The API stays responsive while a job runs.
- **Bounded work.** `CURATOR_MAX_QUESTIONS` caps questions, `CURATOR_MAX_DEEP` caps the
  expensive depth, and `CURATOR_RUN_TIMEOUT_MIN` terminates runs that hang.
- **Failures are visible.** Failed jobs keep their error, retry once, then fail the project
  with the reason attached to the stage. Submission failures become audited run attempts, and
  exhausted research leaves a visible gap in a `partial` paper rather than a silent `done`.
- **Cancellation is guarded, not an all-stage fence.** Recorded runs are terminated, and
  publication and job completion cannot overwrite a cancellation. Scope/research entry and some
  plan-completion status writes are not all cancellation-conditional.
- **Model choice is the wall-clock dial.** The same probe takes ~30 s on flash and ~180 s on a
  reasoning model; choose per project rather than per deployment.

## Tests

```bash
PYTHONWARNINGS=error::ResourceWarning PYTHONPATH=. \
  python3 -m unittest discover -s tests -t . -v
```

**127 network-free tests** cover JSON extraction, plan clamping and IDs, citation collapsing,
usability gates, estimate profiles, config guards, per-request model selection (validation,
provider resolution, endpoint probing, runtime binding), provider-chain routing and isolation
between projects. The newer cases run the pipeline against real SQLite: submission-failure audit
and retry, superseded-report fallback, extension budgets and plan sync, cancellation and
publication races, job-idempotent replay, legacy paper-row migration, and connection lifecycle.
CI runs the suite on every push to `main` with `PYTHONWARNINGS=error::ResourceWarning`, so a
leaked SQLite handle fails the build.

## Security

- Binds to `127.0.0.1` by default. Binding wider **requires** `CURATOR_API_TOKEN`; the service
  refuses to start otherwise.
- The production compose runs read-only, drops all capabilities, sets `no-new-privileges`, and
  runs as UID 1000 (`CURATOR_UID`/`CURATOR_GID` to match `./state`).
- Secrets come from the environment; nothing is baked into the image or committed.
- The API caps request bodies at 1 MiB, concurrent connections at 32, and socket reads at
  330 s; `wait` itself is capped at 300 s.
- Report text is untrusted input: it is quoted as evidence, never executed, and never allowed to
  drive host actions.
- Citation verification makes outbound HEAD/GET requests and follows redirects without a
  private-address egress guard. Keep the service on trusted networks or add an egress policy
  before widening exposure.

## Known limitations

- One project is processed at a time — deliberate, see above.
- Without the grader there is no quality signal beyond usability, and retries only fire on
  failures.
- Only `briefing_v1` is implemented. Formats are a registry (`curator/formats/`); a new format
  is a new entry, not a rewrite.
- Estimates come from per-depth medians; they are a planning aid, not a promise.
- Grades are editorial (internal consistency and citation support), not fact-checking.

## License

MIT — see `LICENSE`.
