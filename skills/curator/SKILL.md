---
name: curator
description: "Deep research: topic to a cited Curator paper."
version: 2.0.0
category: research
license: MIT
author: Hermes Agent
tags: [research, papers, ldr, orchestration]
metadata:
  hermes:
    tags: [research, papers, ldr, orchestration]
    related_skills: [ldr-ops, deep-research-workflow]
---

# Curator — deep research protocol

Curator turns one topic into one cited paper. It scopes the landscape, plans themes and
questions, runs them through Local Deep Research (LDR), rejects unusable reports, optionally
grades them, and merges the result into a versioned briefing.

This skill is the **caller protocol**. The service owns the pipeline; do not reimplement it
downstream.

## When to use

Use when the user wants depth that should end as a paper: "research X properly", "go deep on
X", "give me the full picture on X", "write a paper about X". The deliverable is the paper.

Do not use it for quick lookups or single facts — use `ldr_quick_research` or ordinary web
tools. Ingesting the paper into a knowledge base is a separate decision; never do it unless
the user asks.

## Preconditions

- The service is reachable at `CURATOR_URL` (client default `http://127.0.0.1:9132`).
- A bearer token is available in `CURATOR_API_TOKEN`.
- `scripts/client.py` exists in the Curator checkout; run it from the repository root.

If either value is missing, ask for it. Never invent or guess credentials.

```bash
curl -fsS "$CURATOR_URL/health/ready"
python3 scripts/client.py list
```

## Protocol

### 1. Create

```bash
python3 scripts/client.py create "<topic>"
```

Scoping starts immediately (typically 1–3 minutes). Do not announce a plan before the status
is `awaiting_approval`.

### 2. Wait for the plan

```bash
python3 scripts/client.py wait <project_id>   # blocks up to 4 minutes, returns on change
```

Loop with `wait`; a timeout is normal, not an error. At `awaiting_approval`, show a compact
plan:

- themes and their questions, with depth (`quick`, `standard`, `deep`)
- the estimate: paper count, wall-clock range, confidence
- deferred themes from auto-narrowing, if any

Then ask one question: approve as-is, or adjust. The approval gate is the only human decision
the pipeline needs; do not ask the user to hand-pick question counts or depths.

### 3. Approve

Only after the user approves:

```bash
python3 scripts/client.py approve <project_id>
```

Approval submits the full research budget. Never approve a project as a smoke test.

### 4. Research

Keep calling `wait`. Post a milestone line when the stage changes, for example
`researching 3/8`, then `synthesizing`. Do not start a second project for the same request.

### 5. Deliver

```bash
python3 scripts/client.py paper <project_id> --out <slug>.md
```

Show the executive summary in chat, give the saved path, and mention the paper version. Offer
to quote specific sections instead of pasting the whole paper.

## Commands

| Command | Purpose |
|---|---|
| `create "topic"` | create a project; scoping starts immediately |
| `wait <id>` | block until the next state change |
| `status <id>` | status, stage, plan, estimate, progress, pinned models |
| `approve <id>` | approve the plan and start research |
| `paper <id> --out <file>` | write the current paper version to disk |
| `extend <id> "instruction"` | revise the plan and produce the next version |
| `research <id>` | requeue failed or missing questions |
| `synthesize <id>` | rebuild the paper from current evidence |
| `cancel <id>` | stop an active project |
| `list` | list projects |

## Model selection

Three legs can be pinned per project with flags on `create`, `approve`, `extend`, `research`
and `synthesize`:

- `--research-provider` / `--research-model` — the model LDR uses for each report
- `--synth-provider` / `--synth-model` — the model for theme sections and the merge
- `--planner-model` — planning and extension edits

Omit the flags to inherit deployment defaults. `GET /v1/llm/providers` shows which providers
resolve and whether a key is present; local providers are reachability-checked before a job
is queued.

## Extending a finished paper

```bash
python3 scripts/client.py extend <id> "go deeper on theme 3"
python3 scripts/client.py research <id>     # retry gap/failed questions only
python3 scripts/client.py synthesize <id>   # rebuild from existing evidence only
```

Curator decides whether an extension adds a question, deepens one, or retires one. Only the
delta is researched, unchanged sections are reused when their evidence is unchanged, and the
paper becomes `v2`. Never create a new project to go deeper.

## Failure handling

| Signal | Meaning | Action |
|---|---|---|
| `401` | token missing or mismatched | align `CURATOR_API_TOKEN` with the service |
| `409` on `approve` | not in `awaiting_approval` | inspect `status`; do not force it |
| `409` on `extend` / `synthesize` | job active, or state is not `done` / `partial` / `failed` | wait for the job, then retry from a terminal state |
| `409` on `research` | state is not `partial` / `failed`, or a job is active | wait, or use `extend` |
| `409` on `cancel` | project already terminal | nothing to cancel |
| `status=failed` | stage error persisted after retries | read `error`; fix the cause, then use `research`, `synthesize` or `extend` as appropriate |
| `status=partial` | at least one question has no usable report | deliver, but name the gaps |
| `grade n/a` | grader unavailable or slower than the grading window | not a paper failure; check grader health only if the user cares |
| `health/ready` fails | service or database is down | report it; do not queue work |
| `LLM output truncated` during synthesis | reports are intact, section budget too small | raise the synthesis budget, then `synthesize`; never `research` |
| `wait` times out | no state change within the window | call `wait` again |

## Rules

- Approval is the only human gate; it spends the full budget. Do not approve as a smoke test —
  to verify a deployment, create, wait for `awaiting_approval`, then cancel.
- Do not poll faster than every ~20 seconds; `wait` already blocks server-side.
- Do not run two projects for the same request.
- Do not fall back to web search while a Curator project is active.
- Do not present a `partial` paper as complete.
- Do not call LDR directly for a Curator run; the service owns submission, retries and grading.

## Reference

- `references/api.md` — HTTP endpoints, status lifecycle and the action-state matrix.
