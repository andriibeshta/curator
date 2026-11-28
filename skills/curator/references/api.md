# Curator HTTP API

Base URL: `CURATOR_URL`, default `http://127.0.0.1:9132`. All `/v1/*` routes require
`Authorization: Bearer <CURATOR_API_TOKEN>`. `/health/live` and `/health/ready` are
unauthenticated.

## Health and capabilities

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health/live` | process is alive |
| `GET` | `/health/ready` | database and worker are ready |
| `GET` | `/v1/formats` | available output formats |
| `GET` | `/v1/llm/providers` | resolved providers and key presence (never keys) |

`/v1/llm/providers` returns the deployment default provider, planner and synth models, plus
one entry per resolvable provider with `key_set` and `source` (`service` or `ldr`).

## Projects

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/projects` | create a project and start scoping |
| `GET` | `/v1/projects` | list the 50 most recent projects |
| `GET` | `/v1/projects/{id}` | status, stage, plan, estimate, progress, jobs, probes, pinned models |
| `GET` | `/v1/projects/{id}/wait?timeout=240&after=…` | long-poll until a change |
| `GET` | `/v1/projects/{id}/questions` | questions and runs (debug) |
| `GET` | `/v1/projects/{id}/paper?version=N` | paper markdown, metadata and path |

`wait` accepts `timeout` up to 300 seconds. It returns when `updated_at` differs from `after`,
or returns the current state when the timeout expires; a timeout is not an error. Omit `after`
to return immediately. The response is the project detail object, not just a status string.

`POST /v1/projects` returns `201 {"project": {...}}` and starts the scope job. `GET` list
returns the 50 most recent projects; there is no pagination parameter.

`paper` returns the latest version by default. Versions are assigned in order (`v1`, `v2`, …),
and the response contains `project_id`, `version`, `meta`, `path` and `content`.

## Actions

| Method | Path | Body | Purpose |
|---|---|---|---|
| `POST` | `/v1/projects/{id}/approve` | optional `llm` | approve the plan and start research |
| `POST` | `/v1/projects/{id}/extend` | `instruction`, optional `llm` | add/deepen/retire questions |
| `POST` | `/v1/projects/{id}/research` | optional `llm` | requeue failed or missing questions |
| `POST` | `/v1/projects/{id}/synthesize` | optional `llm` | rebuild from current evidence |
| `POST` | `/v1/projects/{id}/cancel` | — | stop an active project |

`cancel` marks queued jobs cancelled and terminates open LDR runs; confirm the project reaches
`cancelled` before deleting anything locally.

Action responses: `approve`, `extend`, `research` and `synthesize` return `202` with a `job_id`
(and `status` or `requeued` where applicable); `cancel` returns `200 {status, jobs_cancelled}`.

## Create body

```json
{
  "topic": "Ceph versus MinIO for a small object store",
  "format": "briefing_v1",
  "llm": {
    "research": {"provider": "deepseek", "model": "deepseek-v4-flash"},
    "synth": {"provider": "openrouter", "model": "deepseek/deepseek-v4.1-flash-1017"},
    "planner": {"model": "anthropic/claude-haiku-5.5"}
  }
}
```

`format` defaults to `briefing_v1`. `llm` is optional. Each leg accepts `provider`, `model` or
both. `research` drives LDR; `synth` drives sections and merge; `planner` is optional and keeps
its own model unless specified. A provider without a configured endpoint is rejected before a
job is queued.

## Status lifecycle

`new → scoping → planning → awaiting_approval → researching → synthesizing → done | partial |
failed | cancelled`

## Action-state matrix

| Action | Allowed from | Otherwise |
|---|---|---|
| `approve` | `awaiting_approval` | `409` |
| `extend`, `synthesize` | `done`, `partial`, `failed` with no active job | `409` |
| `research` | `partial`, `failed` with no active job | `409` |
| `cancel` | any non-terminal state | `409` |

## Response fields

Project detail includes:

- `project_id`, `topic`, `format`, `status`, `stage`, `paper_version`
- `created_at`, `updated_at`
- `plan` (themes, questions, deferred), `estimate` (papers, wall minutes, confidence, basis)
- `progress` (`settled`, `total`, `by_status`), `recent_jobs`, `probes`, `llm`

Paper response: `{project_id, version, meta, path, content}`. `meta` includes word count,
reference count and unreachable URLs. A missing paper returns `404`.

## Errors

| Status | Meaning |
|---|---|
| `400` | missing topic, unknown format, invalid `llm`, or provider without an endpoint |
| `401` | missing or wrong bearer token |
| `404` | unknown project or no paper at that version |
| `409` | action not allowed from the current state, or a job is active |
| `500` | stage or configuration failure; read the project `error` field |

Errors use `{"error": "..."}`. Treat `409` as a state signal, not a transient failure.
