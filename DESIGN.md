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

Each stage commits its progress to SQLite before moving on, so a restart resumes from the last
checkpoint rather than starting over. Jobs are rows in the same database and are claimed from a
queue; one worker processes them in order by default. There is no broker and no separate writer
process.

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
depth. A second failure falls back to any earlier usable report — including one superseded by a
low-grade rerun — and only then becomes an explicit gap in the paper rather than a silent
omission or an endless loop. Grades are editorial opinions; they can trigger one deepen, but they
never weight content or decide truth.

**Synthesis is per-theme, then merged.** Each section is written against a focused evidence set,
so one bad theme costs one retry instead of the whole paper. The merge pass owns the executive
summary, cross-theme synthesis, conflicts and open questions — the parts that need the whole
picture.

**Extension is delta research.** Adding a question, deepening a theme or retiring one never
re-runs settled research. Retired questions keep their rows and reports but leave the active
plan, sections and paper counts. Unchanged sections are reused verbatim; the version number moves
and the previous paper stays retrievable. Every extension validates the planner's response before
mutating state, applies retirements first so they free budget, and then rebuilds the active plan
from SQLite, so ids, texts and depths match the research that will actually run.

**Cancellation is a first-class state.** Cancelling marks queued jobs cancelled, terminates and
closes recorded in-flight LDR runs, stops the research poll loop and stops probes between status
checks. Synthesis checks cancellation before publishing; a conditional project write makes a
cancel that landed during synthesis win, and a cancelled job cannot later be marked done, failed
or requeued. A cancelled project must not keep consuming the single worker.

The guarantee is bounded. Cancellation is enforced at recorded run termination, synthesis
publication and job completion. Entry into the scope and research stages, and some
plan-completion status writes, are not all cancellation-conditional, so a stage that already
passed its check can still write its own progress row.

**Model choice belongs to the project.** A project may pin three independent legs — `research`
(what LDR runs), `synth` (sections and merge) and `planner`. The research leg wins over both
the deployment default and LDR's global setting. Providers other than the service's own
endpoint resolve by convention from LDR settings (`llm.<provider>.url` / `.api_key`), so new
models need no new service configuration; local providers are reachability-checked before a
job is queued. The estimate reports the basis it used (`hosted model` vs `local model`).

**The service is boring on purpose.** One container, SQLite with WAL, one worker by default,
bearer token, no external queue, no broker. It must be installable on a laptop as easily as
beside LDR and a grader.

## Recovery and publication

**A restart adopts run rows; it does not re-plan them.** Startup returns jobs left `running` to
the queue. Research then polls every open run row rather than treating its question as
unsubmitted: a pending question with an open run is skipped, a `researching` question without one
returns to `pending`, and a failed submission gets a failed run row that enters the normal
retry/gap budget.

External calls are at-least-once before a durable checkpoint. LDR or the LLM may have accepted a
request whose run row was not committed before the crash; that request can be sent again. A
completed report not yet fetched is fetched on the next poll. The checkpoint makes recovery
predictable; it does not make external work exactly-once.

**Publication is job-scoped and transactional.** A synthesis job publishes at most one version.
`papers.job_id` records the owning job under a unique partial index, so replaying that job finds
its paper and only repairs the readable aliases — it never synthesizes `vN+1`. The write order is:

1. `paper.vN.md`, atomically (sibling temp file, then rename)
2. one SQLite transaction: UPSERT the paper row and advance the project's `paper_version` and
   verdict together
3. `paper.meta.json`, then `paper.md` (derived aliases)

The database never points at a missing versioned file. If cancellation won the race, the
conditional project update matches no row, the transaction rolls back, and the versioned file is
restored or removed. Aliases are written only after the commit; a crash between the two leaves
them stale, and replaying the job repairs them from the committed version without moving them
backwards. Legacy rows with a NULL `job_id` stay valid and are repaired in place by the UPSERT at
the same version; the additive migration adds the column and the partial index on startup.

**Evidence is retained, including superseded attempts.** A low-grade retry marks the earlier run
`superseded` but keeps its report. `best_run` considers completed and superseded rows that have a
report path, so a failed retry or deepening falls back to the best earlier evidence instead of
creating a gap. Reports, sections, failed attempts and paper versions are never deleted.

**The plan follows the database.** After research and after every extension, the stored plan is
rebuilt from the active theme and question rows. The stored plan contributes only what SQLite
does not keep: topic, scope note, deferred list, confidence, per-theme descriptors and each
question's expected evidence. Extensions apply retirements first, share the initial plan's
question, theme, per-theme and deep-run budgets, defer themes that do not fit, count other
no-ops as skipped, and keep at least one active question. The estimate is recomputed from the
resulting depths and the effective research provider, using the same estimate model and
effective-provider basis as the initial plan.
Research-completion sync persists low-grade depth escalation before synthesis; the estimate stays
the original planning-time estimate by design.

## Invariants

1. No stage advances its durable state without committing it to SQLite.
2. A question is `done` only when a usable report exists; everything else is visible.
3. The paper never claims more than its evidence: gaps, weak sections and unreachable sources
   are named in the document.
4. A restart adopts open run rows, so a question with a recorded in-flight run is not submitted
   twice. A request that reached LDR before its run row was committed may still repeat; external
   calls are at-least-once before a durable checkpoint.
5. Cancelling terminates recorded runs, blocks synthesis publication and prevents a cancelled job
   from finishing as done; it is not an all-stage fence (see above).
6. Estimates and reality use the same model; drift is a defect.

## Failure policy

| Failure | Behaviour |
|---|---|
| LLM endpoint down | stage fails after retries; project error names the endpoint |
| LDR rejects a submission | recorded as a failed run; shared retry/gap budget applies |
| Report unusable (failure page, no sources, too short) | treated as a failed attempt |
| Run exceeds the per-run ceiling | terminated, retried once, then gap or earlier evidence |
| Grader unreachable | paper ships without grades; reason recorded |
| Process restart | stale jobs requeue; open runs are adopted; an unrecorded submission may repeat |
| Crash during publication | versioned file may be orphaned; paper row and project pointer commit together; job replay repairs aliases |
| Cancellation mid-stage | recorded runs terminated; publication and job completion guarded; an earlier stage write may still land |

## Non-goals

- No web UI, no multi-tenant isolation, no knowledge-base ingest.
- No automatic model routing: the deployment default applies unless a project pins a leg.
- No claim of factual verification: grades are editorial, sources are cited, readers verify.
