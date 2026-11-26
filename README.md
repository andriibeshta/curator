# research-engine

A topic goes in; a cited briefing comes out. The engine plans what to research,
runs those questions through [Local Deep Research](https://github.com/LearningCircuit/local-deep-research)
(LDR), validates and optionally grades every report, then synthesizes one paper.

It is a scheduler and editor, not a search engine: LDR does the searching, an
optional grader does the scoring, and the engine decides what is worth asking,
what is trustworthy, and how it all fits together.

```
topic
  -> scope     1-2 landscape probes: which sub-literatures exist?
  -> plan      themes -> questions, depth per question, size estimate   [approval]
  -> research  N LDR runs, validated, graded, retried once on failure
  -> themes    one written section per theme, citations preserved
  -> merge     executive summary, cross-theme, conflicts, open questions
  -> publish   versioned paper + evidence appendix
```

## Requirements

| Component | Why |
|---|---|
| **Local Deep Research** | executes the research questions and returns cited reports |
| **An OpenAI-compatible LLM endpoint** | planning, theme synthesis, merge (any provider; local works) |
| **Docker** (optional) | packaged service; the CLI runs without it |
| **A grader service** (optional) | scores each report; without it papers ship with `grade n/a` |

## Quickstart (Docker)

```bash
git clone https://github.com/andriibeshta/research-engine.git
cd research-engine
cp .env.example .env
$EDITOR .env          # LDR URL + credentials, LLM base/key/models, API token
mkdir -p state
# If your user is not UID 1000, match the container to it so ./state stays writable:
export ENGINE_UID=$(id -u) ENGINE_GID=$(id -g)
docker compose up -d --build
curl -fsS http://127.0.0.1:9132/health/ready
```

Create a project and drive it:

```bash
TOKEN=$(grep ^ENGINE_API_TOKEN= .env | cut -d= -f2-)
API=http://127.0.0.1:9132

curl -s -X POST $API/v1/projects -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"topic":"Ceph versus MinIO for a small self-hosted object store"}'

# poll: scoping -> planning -> awaiting_approval
curl -s $API/v1/projects/<id> -H "Authorization: Bearer $TOKEN"
curl -s -X POST $API/v1/projects/<id>/approve -H "Authorization: Bearer $TOKEN"
# when status is done/partial
curl -s $API/v1/projects/<id>/paper -H "Authorization: Bearer $TOKEN"
```

`scripts/client.py` wraps the same calls (`create`, `wait`, `approve`, `paper`,
`extend`, `research`, `synthesize`).

## Local development

```bash
python3 -m pip install -r requirements.txt
export ENGINE_DATA_DIR=./data
export ENGINE_ENV_FILE=./.env      # optional dotenv for local runs
export PYTHONPATH=.

python3 -m unittest discover -s tests -t . -v

# run the whole pipeline in-process, no HTTP service
python3 -m engine.cli run "your topic" --auto-approve
python3 -m engine.cli status <project_id>
```

## Configuration

Everything is environment-driven; no host-specific defaults.

| Variable | Default | Meaning |
|---|---|---|
| `ENGINE_DATA_DIR` | `./data` | SQLite database and per-project files |
| `ENGINE_HOST` / `ENGINE_PORT` | `127.0.0.1` / `9132` | listen address and port |
| `ENGINE_API_TOKEN` | — | bearer token; **required** for non-loopback binds |
| `LDR_BASE` | `http://127.0.0.1:5000` | LDR instance |
| `LDR_USER` / `LDR_PASS` | — | LDR credentials |
| `ENGINE_LLM_BASE` | — | OpenAI-compatible base URL, e.g. `https://api.deepseek.com/v1` |
| `ENGINE_LLM_API_KEY` | — | key for that endpoint (`DEEPSEEK_*` accepted as aliases) |
| `ENGINE_PLANNER_MODEL` | — | model for scoping, planning, extension |
| `ENGINE_SYNTH_MODEL` | — | model for theme sections and the merge |
| `GRADER_BASE` / `GRADER_TOKEN` | `http://127.0.0.1:9131` / — | optional grader service |
| `ENGINE_MAX_THEMES` | `6` | planner cap |
| `ENGINE_MAX_QUESTIONS` | `12` | papers per run |
| `ENGINE_MAX_DEEP` | `4` | cap on expensive `deep` questions |
| `ENGINE_GRADE_THRESHOLD` | `5.0` | below this: retry once, then flag |
| `ENGINE_RETRY_ON_LOW_GRADE` | `1` | retries per question |
| `ENGINE_RUN_TIMEOUT_MIN` | `60` | a research run older than this is terminated and retried |
| `ENGINE_PROBE_TIMEOUT_MIN` | `8` | scoping probe budget; expired probes are terminated and recorded |
| `ENGINE_RESEARCH_PROVIDER` / `_MODEL` | — | deployment-wide default for the LDR research model (per-project `llm` overrides it) |
| `ENGINE_BIND_IP` / `ENGINE_PUBLISH_PORT` | `127.0.0.1` / `9132` | compose port binding |
| `ENGINE_SHARED_NETWORK` | — | attach to an existing Docker network (see `docker-compose.shared-network.yml`) |

## API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/projects` | `{topic, format, llm?}` -> project + scope job |
| `GET` | `/v1/projects` | list |
| `GET` | `/v1/projects/{id}` | status, stage, plan, estimate, progress |
| `GET` | `/v1/projects/{id}/wait?timeout=240&after=...` | long-poll until a change |
| `POST` | `/v1/projects/{id}/approve` | approve the plan and start research |
| `POST` | `/v1/projects/{id}/extend` | `{instruction}` -> add/deepen/retire questions |
| `POST` | `/v1/projects/{id}/research` | requeue failed/gap questions |
| `POST` | `/v1/projects/{id}/synthesize` | rebuild the paper from current evidence |
| `POST` | `/v1/projects/{id}/cancel` | stop the project |
| `GET` | `/v1/projects/{id}/paper?version=N` | markdown + metadata |
| `GET` | `/v1/projects/{id}/questions` | questions and runs (debug) |
| `GET` | `/health/live`, `/health/ready` | liveness, DB + worker health |

Project status: `new -> scoping -> planning -> awaiting_approval -> researching
-> synthesizing -> done | partial | failed | cancelled`.

### Per-request model selection

Two different models do two different jobs, and both can be pinned per request:

- **`research`** — the model LDR uses to write each paper (any provider/model pair
  LDR knows; local endpoints included).
- **`synth`** — the model this service uses for theme sections and the merge.
- **`planner`** — optional; keeps its own model and inherits `synth`'s endpoint
  unless set explicitly.

```jsonc
POST /v1/projects
{
  "topic": "…",
  "format": "briefing_v1",
  "llm": {
    "research": {"provider": "deepseek", "model": "deepseek-v4-flash"},
    "synth":    {"provider": "deepseek", "model": "deepseek-v4-pro"}
  }
}
```

Omit `llm` to inherit the deployment defaults (`ENGINE_RESEARCH_PROVIDER/_MODEL`,
`ENGINE_PLANNER_MODEL`, `ENGINE_SYNTH_MODEL`). The selection is stored on the
project, applied to every stage, and echoed by `GET /v1/projects/{id}`; send
`llm` again on `/synthesize`, `/extend`, `/research` or `/approve` to re-pin it
(e.g. rebuild a finished paper on a stronger model).

Providers other than the service's own `ENGINE_LLM_BASE` endpoint are resolved
from LDR's settings by convention (`llm.<provider>.url`, `llm.<provider>.api_key`),
so no extra keys are needed here. Local providers are reachability-checked at
request time: a powered-off model host returns `400` instead of queueing a job
that can only hang. Invalid keys, empty legs and unknown providers are rejected
up front.

## How it behaves

- **Scoping decides the size.** One or two cheap landscape probes; themes come
  from distinct sub-literatures, not from a fixed template. A scope that exceeds
  one paper is narrowed automatically and the cut themes are listed as deferred.
- **`completed` is not a paper.** Every report passes a usability check
  (failure pages, under 80 words, bare source lists, zero sources) before it can
  feed synthesis.
- **Evidence is never silently lost.** A failed retry falls back to an earlier
  usable report; a question that truly fails twice becomes a visible gap and the
  paper is marked `partial`.
- **Grades are editorial, not factual.** They gate retries and are shown in the
  appendix; the merge pass names conflicts instead of averaging them.
- **Papers are versioned and extendable.** "Go deeper on theme 3" adds or
  deepens questions, researches only the delta, reuses unchanged sections and
  produces `v2`.
- **Resumable.** All state is in SQLite; a restart re-queues interrupted work and
  adopts research runs that are still in flight.

## Output layout

```
$ENGINE_DATA_DIR/
  engine.db
  projects/<project_id>/
    reports/<qid>.a<attempt>.md|json
    sections/<theme_id>.md
    paper.md                # latest
    paper.vN.md             # every version
    paper.meta.json
```

## Security notes

- Binds to `127.0.0.1` by default. Binding wider requires `ENGINE_API_TOKEN`;
  the service refuses to start otherwise.
- The container is `read_only`, drops all capabilities, and runs as UID 1000
  (override with `ENGINE_UID`/`ENGINE_GID` so the state volume stays writable).
- Secrets are read from the environment; no credentials are stored in the image.

## Limitations

- One project is processed at a time: LDR's own concurrency is the bottleneck,
  and a second project would only contend for the same model.
- The grader is a separate service; without it there is no quality signal beyond
  usability, and retries only fire on failures.
- Only the `briefing_v1` format is implemented. Formats are a registry
  (`engine/formats/`), so an academic-paper format is a new entry, not a rewrite.
- Estimates come from per-depth medians and are a planning aid, not a promise.

## License

MIT — see `LICENSE`.
