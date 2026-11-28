# Curator

A topic goes in, one cited paper comes out. Curator plans what is worth researching, runs those questions through [Local Deep Research](https://github.com/LearningCircuit/local-deep-research) (LDR), rejects unusable reports, optionally grades each one, and then writes a single paper from what survived.

It is an **editor and scheduler, not a search engine**: LDR does the searching, an optional grader does the scoring, and Curator decides what deserves a question, what counts as evidence, and how the pieces fit into one argument.

```
topic
  -> scope     1-2 landscape probes: which sub-literatures exist, how big is this?
  -> plan      themes -> questions, depth per question, size estimate   [approval gate]
  -> research  N LDR runs, usability-checked, graded, retried once on failure
  -> themes    one written section per theme, citations preserved
  -> merge     executive summary, cross-theme synthesis, conflicts, open questions
  -> publish   versioned markdown paper + evidence appendix
```

**Status:** 0.3.7 — Docker-first, bearer-token API, 51 network-free tests, CI on every push. LDR and one OpenAI-compatible LLM endpoint are required; the grader is optional — without it papers ship with `grade n/a`.

## Architecture

```
                topic
                  │
              scope (1-2 LDR probes) ──► themes + questions + estimate
                  │                            │
                  │                     [human approval]
                  │                            │
                  ▼                            ▼
        ┌─────────────────────────────────────────────┐
        │  research stage (bounded worker queue)      │
        │  LDR run ──► usable gate ──► grader ──► retry│
        └─────────────────────────────────────────────┘
                  │  usable reports only
                  ▼
        theme sections ──► merge ──► citation pass
                  │
                  ▼
        paper v1 … vN in SQLite + markdown on disk
                  │
                  ▼
        HTTP API · client CLI · agent tooling
```

- **LDR is the only source of search.** Curator never scrapes; it submits questions and judges what comes back.
- **The service is vendor-neutral.** Any OpenAI-compatible endpoint works for planning and synthesis — hosted or local; the same code path served a 27B local model and hosted flash.
- **State is SQLite, not memory.** A restart re-queues interrupted jobs and adopts research runs that are still in flight.
- **The grader is an adapter, not a dependency.** Low grades trigger one retry and are recorded in the appendix either way.

## Running

Docker is the primary deployment:

```bash
docker compose ps
docker logs --tail=100 -f curator
docker compose restart curator
```

Health (unauthenticated):

```bash
curl -s http://127.0.0.1:9132/health/live
curl -s http://127.0.0.1:9132/health/ready
```

Drive a project with the bundled client (`scripts/client.py`, reads `CURATOR_URL` and `CURATOR_API_TOKEN`):

```bash
export CURATOR_URL=http://127.0.0.1:9132 CURATOR_API_TOKEN=…

./scripts/client.py list
./scripts/client.py create "Ceph versus MinIO for a small object store"
./scripts/client.py wait prj_…        # scoping -> awaiting_approval
./scripts/client.py approve prj_…
./scripts/client.py status prj_…
./scripts/client.py paper prj_… --out paper.md
```

Deploy a new build to a Docker host:

```bash
CURATOR_COMPOSE_FILES="-f docker-compose.yml -f docker-compose.shared-network.yml" \
  ./deploy.sh user@host /srv/curator
```

`deploy.sh` builds the image locally, ships it as a tarball, loads it on the host and restarts the stack. Then prove the artifact rather than the exit code: `docker exec curator cat /app/VERSION` and `curl -sf …/health/ready`.

### Minimal `docker-compose.yml` (OpenRouter + LDR)

Curator is an orchestrator, not a model host: it needs an **OpenRouter key** for planning and
synthesis and a **reachable LDR** for research. The compose file below sets both explicitly.
Copy it over `docker-compose.yml` in the repository root, create the four-value `.env`, and it
runs.

```yaml
name: curator

services:
  curator:
    build: .
    image: curator:0.3.7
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

`.env` — a token, the OpenRouter key, and the LDR login (replace the three placeholders):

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

Run Compose in a shell without exported `CURATOR_*` or `LDR_*` variables: an exported value
overrides `.env` during interpolation and silently changes the token or endpoint.

Then:

```bash
mkdir -p state          # must be writable by UID 1000 (the image user)
docker compose up -d --build
curl -sS http://127.0.0.1:9132/health/ready

TOKEN=$(grep ^CURATOR_API_TOKEN= .env | cut -d= -f2-)
curl -sS -H "Authorization: Bearer ***" http://127.0.0.1:9132/v1/llm/providers
```

Required keys are active; optional keys are commented with their defaults and effect — uncomment
to override. `CURATOR_IMAGE`, `CURATOR_BIND_IP`, `CURATOR_PUBLISH_PORT`, `CURATOR_UID`,
`CURATOR_GID` and `CURATOR_SHARED_NETWORK` are variables of the repository's full compose file,
not settings the service reads.

`/v1/llm/providers` is the real wiring check: it resolves the LDR session and reports the
resolved endpoint and models without exposing keys. A `200` with `"key_set": true` under
`openrouter` means planning, synthesis and research are connected. Any run that cannot reach
LDR or the model endpoint fails visibly in the project status, not silently.

To run a prebuilt image instead of building, delete `build: .`, load the tarball that
`deploy.sh` produces (`docker load -i curator-0.3.7.tar.gz`), then `docker compose up -d`.
The repository's full `docker-compose.yml` adds the production settings this example leaves
out — read-only root, dropped capabilities, healthcheck, logging, restart policy, UID/GID and
bind-address variables — and `docker-compose.shared-network.yml` joins an existing Docker
network when LDR and the grader run as sibling containers.

## Quickstart (fresh install)

```bash
git clone https://github.com/andriibeshta/curator.git
cd curator
cp .env.example .env
$EDITOR .env            # API token, OpenRouter key, LDR url + credentials
mkdir -p state
export CURATOR_UID=$(id -u) CURATOR_GID=$(id -g)   # if you are not UID 1000
docker compose up -d --build
curl -fsS http://127.0.0.1:9132/health/ready
```

The native path needs no Docker at all:

```bash
python3 -m pip install -r requirements.txt
export CURATOR_DATA_DIR=./data CURATOR_ENV_FILE=./.env PYTHONPATH=.
python3 -m curator.cli run "your topic" --auto-approve   # whole pipeline in-process
```

## CLI

```bash
./scripts/client.py create "topic"                    # -> prj_…; scoping starts immediately
./scripts/client.py create "topic" --research-model deepseek-v4-pro --synth-model deepseek-v4-flash
./scripts/client.py wait prj_…                        # block until the next state change
./scripts/client.py status prj_…                      # status, stage, plan, progress, pinned models
./scripts/client.py approve prj_…                     # approve the plan, start research
./scripts/client.py paper prj_… --out paper.md        # write the current version to disk
./scripts/client.py extend prj_… "go deeper on theme 3"   # -> v2, only the delta is researched
./scripts/client.py research prj_…                    # re-queue failed/gap questions
./scripts/client.py synthesize prj_…                  # rebuild from current evidence
./scripts/client.py cancel prj_…
./scripts/client.py list
```

Commands are pipe-friendly (`status prj_… | head -1`). The client sets `SIGPIPE` to default so an early-closing reader exits silently instead of raising `BrokenPipeError`.

## HTTP API

Bearer `CURATOR_API_TOKEN`. `/health/live` and `/health/ready` are unauthenticated.

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/projects` | `{topic, format, llm?}` → project + scope job |
| `GET` | `/v1/projects` | list projects |
| `GET` | `/v1/projects/{id}` | status, stage, plan, estimate, progress, pinned models |
| `GET` | `/v1/projects/{id}/wait?timeout=240&after=…` | long-poll until something changes |
| `POST` | `/v1/projects/{id}/approve` | approve the plan, start the research stage |
| `POST` | `/v1/projects/{id}/extend` | `{instruction}` → add/deepen/retire questions |
| `POST` | `/v1/projects/{id}/research` | requeue failed/gap questions |
| `POST` | `/v1/projects/{id}/synthesize` | rebuild the paper from current evidence |
| `POST` | `/v1/projects/{id}/cancel` | stop the project |
| `GET` | `/v1/projects/{id}/paper?version=N` | markdown + metadata |
| `GET` | `/v1/projects/{id}/questions` | questions and runs (debug) |
| `GET` | `/v1/formats` | available output formats |
| `GET` | `/v1/llm/providers` | resolved provider defaults and key presence |
| `GET` | `/health/live`, `/health/ready` | liveness, DB + worker health |

Project status: `new → scoping → planning → awaiting_approval → researching → synthesizing → done | partial | failed | cancelled`.
Extend/synthesize/research/cancel return `409` while a job is active or after a terminal state; approve only from `awaiting_approval`.

```bash
TOKEN=$(grep ^CURATOR_API_TOKEN= .env | cut -d= -f2-)
API=http://127.0.0.1:9132

curl -s -X POST $API/v1/projects -H "Authorization: Bearer ${TOKEN}" \
  -H 'Content-Type: application/json' \
  -d '{"topic":"Ceph versus MinIO for a small self-hosted object store"}'
```

### Per-request model selection

Two models do two different jobs, and both can be pinned per request:

- **`research`** — the model LDR uses to write each report (any provider/model pair LDR knows, local endpoints included).
- **`synth`** — the model this service uses for theme sections and the merge.
- **`planner`** — optional; keeps its own model and inherits `synth`'s *endpoint* unless set explicitly.

```jsonc
POST /v1/projects
{
  "topic": "…",
  "llm": {
    "research": {"provider": "deepseek", "model": "deepseek-v4-flash"},
    "synth":    {"provider": "deepseek", "model": "deepseek-v4-pro"}
  }
}
```

Omit `llm` to inherit the deployment defaults. The selection is stored on the project, applied to every stage, echoed by `GET /v1/projects/{id}`, and can be re-pinned on `approve`/`research`/`synthesize`/`extend` — e.g. rebuild a finished paper on a stronger model. Providers other than the service's own endpoint resolve from LDR's settings by convention (`llm.<provider>.url` + `llm.<provider>.api_key`). For `deepseek`, `openrouter`, `openai` and `xai` the URL is built in when LDR has none, so only the key is needed. `GET /v1/llm/providers` lists what resolves. Local providers are reachability-checked at request time: a powered-off model host returns `400` immediately instead of queueing a job that can only hang.

## How it behaves

- **Scoping decides the size.** One or two cheap landscape probes; themes come from distinct sub-literatures, not a fixed template. A scope that exceeds one paper is narrowed automatically and the cut themes are listed as deferred.
- **`completed` is not a paper.** Every LDR report passes a usability gate first: failure pages, under 80 words, a bare source dump, or zero sources never reach synthesis.
- **Evidence is never silently lost.** A failed retry falls back to an earlier usable report; a question that truly fails twice becomes a visible gap and the paper is marked `partial` instead of pretending completeness.
- **Grades are editorial, not factual.** They gate retries and appear in the appendix; the merge pass names conflicts instead of averaging them away.
- **Papers are versioned and extendable.** "Go deeper on theme 3" adds or deepens questions, researches only the delta, reuses unchanged sections, and produces `v2`.
- **Resumable by construction.** All state lives in SQLite; restarts re-queue interrupted work and adopt in-flight research runs.

## Configuration

Everything is environment-driven; no host-specific defaults.

| Variable | Default | Meaning |
|---|---|---|
| `CURATOR_DATA_DIR` | `./data` | SQLite database and per-project files |
| `CURATOR_HOST` / `CURATOR_PORT` | `127.0.0.1` / `9132` | listen address and port |
| `CURATOR_API_TOKEN` | — | bearer token; **required** for non-loopback binds |
| `LDR_BASE` | `http://127.0.0.1:5000` | LDR instance; compose defaults to `host.docker.internal` |
| `LDR_USER` / `LDR_PASS` | — | LDR credentials |
| `CURATOR_LLM_BASE` | — | OpenAI-compatible base URL, e.g. `https://api.deepseek.com/v1` |
| `CURATOR_LLM_PROVIDER` | `deepseek` | provider name that `CURATOR_LLM_BASE` represents (`openrouter`, `openai`, …) |
| `CURATOR_LLM_PROVIDER_CHAIN` | — | ordered provider chain for models of that vendor, primary first; also the whitelist. One entry = primary only |
| `CURATOR_LLM_API_KEY` | — | OpenRouter key (or key for any compatible endpoint; `DEEPSEEK_*` accepted as aliases) |
| `CURATOR_IMAGE` | `latest` | image tag used by the full compose file (compose-only) |
| `CURATOR_PLANNER_MODEL` | — | model for scoping, planning, extension |
| `CURATOR_SYNTH_MODEL` | — | model for theme sections and the merge |
| `GRADER_BASE` / `GRADER_TOKEN` | `http://127.0.0.1:9131` / — | optional grader service |
| `CURATOR_GRADER_TOKEN_FILE` | — | read the grader token from a file instead of `GRADER_TOKEN` |
| `LDR_COOKIE_FILE` | `~/.ldr_cookies` | LDR session cookie cache |
| `CURATOR_MAX_THEMES` | `6` | planner cap |
| `CURATOR_MAX_QUESTIONS` | `12` | questions per run |
| `CURATOR_MAX_DEEP` | `4` | cap on expensive `deep` questions |
| `CURATOR_GRADE_THRESHOLD` | `5.0` | below this: retry once, then flag |
| `CURATOR_RETRY_ON_LOW_GRADE` | `1` | retries per question |
| `CURATOR_RUN_TIMEOUT_MIN` | `60` | a research run older than this is terminated and retried |
| `CURATOR_PROBE_TIMEOUT_MIN` | `8` | scoping probe budget; expired probes are terminated and recorded |
| `CURATOR_RESEARCH_PROVIDER` / `_MODEL` | — | deployment-wide default for the LDR model (per-project `llm` overrides it) |
| `CURATOR_JOB_ATTEMPTS` / `CURATOR_WORKER_THREADS` | `2` / `1` | retry budget and worker count |
| `CURATOR_BIND_IP` / `CURATOR_PUBLISH_PORT` | `127.0.0.1` / `9132` | compose port binding |
| `CURATOR_UID` / `CURATOR_GID` | `1000` / `1000` | container user; must own `./state` |
| `CURATOR_SHARED_NETWORK` | — | attach to an existing Docker network (`docker-compose.shared-network.yml`) |

## Storage

```
$CURATOR_DATA_DIR/
  curator.db                    SQLite: projects, themes, questions, runs, jobs, papers
  projects/<project_id>/
    reports/<qid>.a<attempt>.md|json    every LDR report, kept for audit
    sections/<theme_id>.md              theme drafts
    paper.md                            latest version
    paper.vN.md                         every version
    paper.meta.json                     estimate, counts, grade rollup
```

Reports, papers, failed attempts and cancelled projects are never deleted — every attempt stays queryable for audit. Theme and question rows are replaced when a plan is rebuilt (`extend`, re-scope), and `paper.vN.md` keeps every published version.

## Reliability and performance

Measured on this deployment (hosted `deepseek-v4-flash` and `deepseek-v4-pro`, plus an earlier 27B local model):

| Path | Measured |
|---|---|
| Scoping probe, hosted flash | ~30–40 s |
| Scoping probe, hosted pro (reasoning) | ~180 s |
| One research question, hosted flash | minutes |
| One research question, local 27B | median **6.9 h** (24 runs, p90 13.3 h) |
| Median report size | ~1,200 words |
| Full briefing (8–12 questions) | estimate is printed in the plan, `basis: hosted model` vs `local` |

- **One project at a time.** LDR's own concurrency is the bottleneck; a second project would only contend for the same model. The API stays responsive while a job runs.
- **Bounded work.** `CURATOR_MAX_QUESTIONS` caps questions per run, `CURATOR_MAX_DEEP` caps the expensive depth, and `CURATOR_RUN_TIMEOUT_MIN` terminates runs that hang instead of pinning a worker forever.
- **Failures are visible.** Failed jobs keep their error, retry twice, then fail the project with the reason attached to the stage.
- **Model choice is the wall-clock dial.** Same probe: ~30 s on flash versus ~180 s on pro. Choose per project rather than per deployment.

## Tests

```bash
cd curator
python3 -m unittest discover -s tests -t . -v
```

**51 network-free tests** cover JSON extraction, plan clamping and IDs, citation collapsing, usability gates, estimate profiles, env/config guards, per-request model selection (validation, provider resolution, endpoint probing, runtime binding), provider-chain routing and runtime isolation between projects. CI runs the suite on every push to `main`.

## Security notes

- Binds to `127.0.0.1` by default; binding wider **requires** `CURATOR_API_TOKEN`, and the service refuses to start otherwise.
- The container is `read_only`, drops all capabilities, runs as UID 1000 by default (`CURATOR_UID`/`CURATOR_GID` to match your state volume), and holds no credentials in the image.
- Secrets come from the environment (`.env`, mode 600); nothing is baked into layers or committed.
- Report text is untrusted input: it is quoted as evidence, never executed, and never allowed to drive host actions.

## Known limitations

- One project is processed at a time — deliberate, see above.
- Without the grader there is no quality signal beyond usability, and retries only fire on failures.
- Only `briefing_v1` is implemented. Formats are a registry (`curator/formats/`): a new format is a new entry, not a rewrite.
- Estimates come from per-depth medians; they are a planning aid, not a promise.
- Grades are editorial (internal consistency and citation support), not fact-checking.

## License

MIT — see `LICENSE`.
