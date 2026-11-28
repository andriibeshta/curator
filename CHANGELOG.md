# Changelog

Released versions, newest first. Tags mark released images.

## 0.3.9 — 2026-11-28

`deploy.sh` now persists the released image tag in the remote `.env`; a later manual
`docker compose up` uses the same image instead of the nonexistent `latest` tag.

## 0.3.8 — 2026-11-28

Production pre-flight: pinned the Python base-image digest and every Python dependency;
bounded HTTP requests (1 MiB bodies, 32 concurrent connections, 330 s socket timeout) and
switched the bearer comparison to `hmac.compare_digest`; made the runtime fixture independent
of ambient environment variables. The portable agent skill ships with this release.

## 0.3.7 — 2026-11-27

Removed the provider-filter helper script and the `CURATOR_LLM_ALLOW_FALLBACKS` toggle. The
chain is the whole policy: one entry means primary only, several entries mean those tiers in
order, and nothing outside the chain can serve.

## 0.3.6 — 2026-11-27

Provider selection is a single ordered fallback chain (`CURATOR_LLM_PROVIDER_CHAIN`): the first
entry is primary, each next entry is one tier down, and the chain is also the whitelist, so no
provider outside it can serve. Removes `CURATOR_LLM_PROVIDER_ONLY` and the `CURATOR_LLM_MAX_PRICE_*`
price caps; the chain is explicit policy instead of a derived price filter.
`scripts/refresh_provider_filter.py` now suggests a chain from live endpoint data.

## 0.3.5 — 2026-11-27

Fallback quality and cost filters: `CURATOR_LLM_PROVIDER_ONLY` (hard whitelist) and
`CURATOR_LLM_MAX_PRICE_PROMPT` / `_COMPLETION` (USD per million tokens). OpenRouter's
`quantizations` filter cannot be used here because DeepSeek does not disclose its quantization
— filtering by `fp8` excludes DeepSeek itself. `scripts/refresh_provider_filter.py` derives the
whitelist from live endpoint data: same quantization floor (fp8 when the reference is unknown)
and never above the reference provider's price.

## 0.3.4 — 2026-11-27

OpenRouter provider preference: `CURATOR_LLM_PROVIDER_ORDER` (e.g. `deepseek`) asks OpenRouter
to serve matching models from those providers first; `CURATOR_LLM_ALLOW_FALLBACKS` controls
whether it may fall back. Routing is applied only when the model's vendor matches an entry, so
an Anthropic planner is not sent a DeepSeek preference. A fallback is logged when the preferred
provider is not the one that served the request.

## 0.3.3 — 2026-11-27

Provider model drift is now visible: if the endpoint serves a model other than the requested
id, the worker logs `requested <id>, provider served <id>`. Pinning a dated snapshot remains
the fix; this makes a routing alias impossible to miss.

## 0.3.2 — 2026-11-27

Client CLI restores the SIGPIPE default: `status | head` (and any early-closing reader) exits
quietly instead of printing a `BrokenPipeError` traceback. Both the shipped `scripts/client.py`
and the Hermes operational copy are fixed.

## 0.3.1 — 2026-11-27

Provider selection made usable off DeepSeek: `CURATOR_LLM_PROVIDER` names the provider that
`CURATOR_LLM_BASE` represents, built-in OpenAI-compatible endpoints cover `deepseek`,
`openrouter`, `openai` and `xai` when LDR has no URL, and `GET /v1/llm/providers` lists what
resolves (keys never exposed).

## 0.3.0 — 2026-11-26

Renamed `research-engine` to `curator`: package, image, container, environment prefix
(`CURATOR_*`), database filename, repository and skills. No behaviour change.

## 0.2.5 — 2026-11-26

Per-project model selection: `llm.research` (the LDR leg), `llm.synth` (sections and merge) and
`llm.planner`, set at creation or re-pinned on approve/research/synthesize/extend. Providers
resolve by convention from LDR settings; local providers are reachability-checked before a job
is queued. The estimate reports `basis` from the effective research provider.

## 0.2.4 — 2026-11-26

Cancellation terminates and closes in-flight LDR runs instead of leaving them `running`.

## 0.2.3 — 2026-11-26

State guards on extend/synthesize/research/cancel; probes recorded and exposed; probe timeout
configurable and enforced; questions report `researching` during a run; estimates distinguish
local from hosted research; citation normalisation no longer hides reference URLs; startup
explains an unwritable data directory.

## 0.2.1 — 2026-11-26

Cancellation honoured by the worker: queued jobs stop and no further questions are submitted.
Portable tree published (no host-specific values, loopback by default, shared-network overlay).

## 0.1.0

First deployable service: scope → plan → approval → research → grade → synthesize, with
`briefing_v1` output.
