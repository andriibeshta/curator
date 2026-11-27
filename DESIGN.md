# Design

Why the engine behaves the way it does. Read this before changing the pipeline.

## Product

Given a topic, produce **one paper** that answers it: a structured briefing built from
independently researched sub-questions, each backed by a cited report.

The paper is the product. Anything downstream (knowledge bases, indexes, chat context) is a
separate concern and deliberately out of scope.

## The shape of a run

```
topic
  └─ scope     1–2 quick landscape probes → themes → questions → estimate
       └─ plan      human approval (the only gate)
            └─ research   one LDR run per question, graded, retried once if weak
                 └─ synthesize   per-theme sections → merge → references → paper v1
                      └─ extend   add / deepen / retire → delta research → paper vN
```

Each stage writes its progress to SQLite before moving on, so a restart resumes rather than
restarts. Jobs are claimed from a queue; one worker processes them in order.

## Decisions and their reasons

**Formats are a registry, not a switch.** Different topics want different documents (briefing,
academic paper, memo). A format is data — a section list and a merge contract — so adding one
does not touch the pipeline.

**The planner emits themes, then questions.** Themes give the paper a spine before any money is
spent and make coverage gaps visible at approval time. Questions are what LDR actually runs.

**Sizing is discovered, not assumed.** One probe estimates the landscape; if the result is thin,
a second, differently-angled probe runs. The estimate shown at approval (papers, wall time,
confidence) is derived from the same numbers the run will use, so a bad estimate is a bug.

**Retry once, then show the gap.** A failed or unusable research run is retried once at the same
depth. A second failure becomes an explicit gap in the paper rather than a silent omission or an
endless loop. Grades are editorial opinions; they can trigger one deepen, but they never weight
content or decide truth.

**Synthesis is per-theme, then merged.** Each section is written against a focused evidence set,
so one bad theme costs one retry instead of the whole paper. The merge pass owns the executive
summary, cross-theme synthesis, conflicts and open questions — the parts that need the whole
picture.

**Extension is delta research.** Adding a question, deepening a theme or retiring one never
re-runs settled research. Unchanged sections are reused verbatim; the version number moves and
the previous paper stays retrievable.

**Cancellation is a first-class state.** Cancelling marks queued jobs cancelled, stops the
research poll loop and stops probes between status checks. A cancelled project must not keep
consuming the single worker.

**Model choice belongs to the project.** A project may pin three independent legs — `research`
(what LDR runs), `synth` (sections and merge) and `planner`. The research leg wins over both
the deployment default and LDR's global setting. Providers other than the service's own
endpoint resolve by convention from LDR settings (`llm.<provider>.url` / `.api_key`), so new
models need no new service configuration; local providers are reachability-checked before a
job is queued. The estimate reports the basis it used (`hosted model` vs `local model`).

**The service is boring on purpose.** One container, SQLite with WAL, bearer token, no external
queue, no broker. It must be installable on a laptop as easily as beside LDR and a grader.

## Invariants

1. No stage advances without its state being committed.
2. A question is `done` only when a usable report exists; everything else is visible.
3. The paper never claims more than its evidence: gaps, weak sections and unreachable sources
   are named in the document.
4. Restarting the process never duplicates research for an in-flight question.
5. Cancelling stops work; it does not merely relabel it.
6. Estimates and reality use the same model; drift is a defect.

## Failure policy

| Failure | Behaviour |
|---|---|
| LLM endpoint down | stage fails after retries; project error names the endpoint |
| LDR rejects a submission | retried once by the job, then the question becomes a gap |
| Report unusable (failure page, no sources, too short) | treated as a failed attempt |
| Run exceeds the per-run ceiling | terminated, retried once, then gap |
| Grader unreachable | paper ships without grades; reason recorded |
| Process restart | queued and running jobs resume from SQLite |

## Non-goals

- No web UI, no multi-tenant isolation, no knowledge-base ingest.
- No automatic model routing: the deployment default applies unless a project pins a leg.
- No claim of factual verification: grades are editorial, sources are cited, readers verify.
