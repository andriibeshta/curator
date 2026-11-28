# Curator HTTP API

Base URL: `CURATOR_URL`, default `http://127.0.0.1:9132`. All `/v1/*` routes require
`Authorization: Bearer <CURATOR_API_TOKEN>`. `/health/live` and `/health/ready` are
unauthenticated.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/projects` | `{topic, format?, llm?}` → project + scope job |
| `GET` | `/v1/projects` | list projects |
| `GET` | `/v1/projects/{id}` | status, stage, plan, estimate, progress, pinned models |
| `GET` | `/v1/projects/{id}/wait?timeout=240&after=…` | long-poll until a change |
| `POST` | `/v1/projects/{id}/approve` | approve the plan, start research |
| `POST` | `/v1/projects/{id}/extend` | `{instruction}` → add/deepen/retire questions |
| `POST` | `/v1/projects/{id}/research` | requeue failed or missing questions |
| `POST` | `/v1/projects/{id}/synthesize` | rebuild the paper from current evidence |
| `POST` | `/v1/projects/{id}/cancel` | stop the project |
| `GET` | `/v1/projects/{id}/paper?version=N` | markdown, metadata and path |
| `GET` | `/v1/projects/{id}/questions` | questions and runs (debug) |
| `GET` | `/v1/formats` | available output formats |
| `GET` | `/v1/llm/providers` | resolved provider defaults and key presence |
| `GET` | `/health/live`, `/health/ready` | liveness, database + worker health |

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

## Create body

```json
{
  "topic": "Ceph versus MinIO for a small object store",
  "format": "briefing_v1",
  "llm": {
    "research": {"provider": "deepseek", "model": "deepseek-v4-flash"},
    "synth": {"provider": "openrouter", "model": "deepseek/deepseek-v4.1-flash-1017"}
  }
}
```

`format` defaults to `briefing_v1`. `llm` is optional; each leg accepts `provider`, `model`
or both. `research` drives LDR, `synth` drives sections and merge, `planner` is optional.

## Response shapes

- Create: `201 {"project": {...}}`
- Status: project fields plus `plan`, `estimate`, `progress`, `recent_jobs`, `probes`
- Paper: `{"project_id", "version", "meta", "path", "content"}`
- Errors: `{"error": "..."}` with `400`, `401`, `404` or `409`

## Notes

- `wait` returns on any `updated_at` change; a client timeout is not a project failure.
- `/v1/llm/providers` reports `key_set` only — never key values.
- Provider resolution for non-default legs uses LDR settings by convention; a provider with
  no endpoint is rejected with `400` before a job is queued.
