# Scrutinize — Patterns & Frameworks Reference

Purpose: catalog the tech stack and reusable *patterns* (not code) in `Scrutinize/backend`,
for reference when building the separate CARE AI / Core Table engine project. This is not
an architecture description of Scrutinize's product logic — see `docs/architecture/architecture.md`
for that. This doc is scoped to "what's worth copying as a pattern."

---

## 1. Tech stack

**Core**: FastAPI ≥0.115, Uvicorn (ASGI), Pydantic Settings ≥2.6, SQLModel ≥0.0.22 (ORM,
Pydantic+SQLAlchemy hybrid), psycopg3 (sync Postgres driver).

**Orchestration/AI**: Burr (state-machine pipeline orchestration), pydantic-ai, OpenAI SDK
≥1.58 (LLM + Whisper), MCP SDK ≥1.0 (Model Context Protocol client), LangSmith (LLM tracing).

**Retrieval**: Qdrant client (vector DB, hybrid dense+sparse), fastembed (local BM25 sparse
embeddings, pre-baked into Docker image), tiktoken.

**Ingestion**: docling (structured PDF parsing), pypdf, reportlab (PDF generation).

**Infra clients**: Celery[redis] ≥5.4, redis ≥5.2, Cloudinary (raw file storage), httpx.

**Dev/test**: pytest ≥8.3, pytest-asyncio (mode=auto), ruff (lint, line-length 100),
bandit (SAST), pip-audit (CVE scan). Optional: E2B (sandboxed code execution, lazy import).

---

## 2. Module layout

```
app/
  api/{v1,v2,v3}/        versioned routers, each with own router.py aggregator
  api/*.py                legacy unversioned routes (coexist with versioned ones)
  core/                   config.py, database.py, deps.py (single DI hub), jwt_security.py,
                           password_security.py, access_log.py, rate_limit.py
  middleware/             ASGI middleware (e.g. rate_limit.py — separate from core/rate_limit.py's logic)
  models/                 SQLModel table classes (user, project, file, segment, conversation, ...)
  schemas/{v1,v2,v3,v4}/  Pydantic I/O schemas, versioned independently of API routes
  services/               business logic, subdivided by *pipeline generation*:
    services/v2/            local-LLM RAG pipeline (orchestrator, gate, rewriter, retriever, ...)
    services/v4/            Burr-orchestrated agent (burr_orchestrator, run_budget, memory_manager, ...)
    services/v5/             retrieval quality upgrades (reranker, context_enricher)
    services/agents/, services/parsing/, + flat top-level services
  tools/                  execution_sandbox.py (E2B), policy.py (permission evaluation)
  workers/                celery_app.py, tasks.py
  evals/                  retrieval_metrics.py, datasets/*.jsonl, results/ (git-ignored, <sha>.json)
  dev/                    dev-only debug/trace UI, gated by DEV_UI setting
```

**Pattern worth copying**: subpackages are numbered by *pipeline generation*, not API semver —
`v4` means "the Burr-based agent", not "API version 4". Schemas track pipeline version
independently of the route version that serves them. This decoupling let the retrieval
approach change three times without breaking API contracts.

---

## 3. Auth & session

- Hand-rolled JWT (HS256, base64url + `hmac.compare_digest`) — no external JWT library.
- Password hashing: PBKDF2-HMAC-SHA256, 100k rounds, `pbkdf2_sha256$<rounds>$<salt>$<key>`
  format, constant-time compare.
- **Two parallel auth layers**, both resolved in `app/core/deps.py`:
  1. Per-person auth — Bearer JWT → `User` lookup, requires `is_verified`.
  2. Multi-tenant project auth (API-key based) — dual-key strategy: `X-Project-Key` header
     carries either an admin key (`scrutinize_sk_...`, full read/write) or a client key
     (`scrutinize_pk_...`, read-only), with Bearer JWT + `X-Project-Id` header as an
     alternative path via `ProjectMember` composite-PK membership.
- RBAC: two-level role hierarchy (`owner`/`member`) for built-in tools; a **separate flat
  permission-string model** for project-registered custom tools, deliberately not forced
  into the role hierarchy — documented rationale: roles and permissions are different
  shapes and conflating them loses information. **Worth copying directly** for CARE AI's
  agent-manifest permission model (tools per agent ≠ roles per user).
- Pattern: **router-level auth dependency** — auth mounted once per router so every route
  is authenticated by default rather than opt-in per-endpoint, plus an explicit tenant-ID
  cross-check to prevent key/session confusion across tenants.
- Multi-tenancy: each project carries `api_key`, `client_key`, `allowed_origins` (JSONB
  CORS allowlist — explicitly documented as defense-in-depth, not the real security
  boundary), `settings` (JSONB per-tenant pipeline overrides).

---

## 4. Database & migrations

- **Raw numbered SQL files, no migration framework** (no Alembic): `migrations/001_*.sql`
  … `026_*.sql`, convention `<3-digit-seq>_<snake_case>.sql`. Idempotent by convention
  (`IF NOT EXISTS`, `ON CONFLICT DO NOTHING`), not by tooling — re-runnable, no down-migrations.
- Some migrations reference an ADR file inline (`-- ADR: docs/decisions/001_...md`) to carry
  the "why" next to the "what". Worth copying.
- **Retrofit pattern worth reusing**: migration 006 shows how to add multi-tenancy to an
  existing single-tenant schema — create the tenant table, insert a sentinel legacy row
  with a fixed UUID, backfill existing rows to it via `UPDATE ... FROM`, then index.
- ORM: SQLModel, sync `Session`, engine/session factory as a FastAPI dependency.
- **Three-store separation of concerns**: Postgres = relational metadata + audit/logging
  (system of record), Qdrant = vector embeddings, Cloudinary = raw files. Each store owns
  exactly one concern — directly analogous to CARE AI's Postgres/Neo4j/Redis split.

---

## 5. Background workers (Celery)

- `Celery("scrutinize", broker=..., backend=...)`, JSON-only serialization,
  `task_track_started=True`.
- `task_always_eager` toggled by environment — defaults to eager/inline in dev, so local
  work needs no broker running.
- **Idle-shutdown pattern** (cost optimization for pay-per-second hosting): Celery
  `task_prerun`/`task_postrun` signals track an active-task counter + last-activity
  timestamp; a daemon thread SIGTERMs the worker after N seconds idle. Disabled in dev,
  ~120s in prod.
- Tasks build their own service graph inline (not via FastAPI's DI container — workers
  aren't in the request/response cycle) and open their own DB session per task.
- Shared wrapper helper standardizes logging/error-handling around every task body.
- **Atomic reindex pattern**: upsert new vectors before deleting stale ones, so a
  concurrent search never sees a gap — worth copying for any "rebuild a derived store"
  job (directly relevant to CARE AI's "Neo4j is a rebuildable copy of Postgres" design).

---

## 6. Orchestration pattern (Burr state machine)

Each pipeline stage is a class implementing Burr's Action protocol, built with already-DI'd
service dependencies (mirrors FastAPI's DI style). Transitions are declarative Python-
expression strings evaluated against shared state, not imperative control flow:

```python
builder = (ApplicationBuilder()
    .with_actions(precheck=..., gate=..., rewrite=..., retrieve=..., synthesize=..., decision=...)
    .with_transitions(
        ("gate", "generic", expr("route == 'generic'")),
        ("gate", "rewrite", expr("route in ['rag', 'web', 'hybrid']")),
        ("decision", "rewrite", expr("retry_target == 'rewrite' and verdict != 'good' and attempt <= max_attempts")),
    )
    .with_entrypoint("precheck").with_hooks(OpenTelemetryBridge()))
```

Patterns worth copying regardless of whether the new project uses Burr or LangGraph:

- **Retry/loop state lives in shared state** (`attempt`, `max_attempts`, `retry_target`,
  `verdict`, `confidence`), not in Python call-stack control flow — makes retries
  inspectable and resumable.
- **Two distinct retry paths at different cost**: a citation-only failure re-synthesizes
  from already-retrieved sources; a low-confidence failure re-queries entirely. Don't
  collapse "retry" into one branch if the failure modes have different costs.
- **A separate run-budget circuit breaker**, independent of the state machine's own logic —
  hard ceilings on attempts/LLM calls/tokens/cost per run, with *different* budget
  constants for a bounded RAG pipeline vs. an open-ended agent loop ("a RAG run answers
  one question once; an agent run is a loop the model steers"). Directly relevant to CARE
  AI's per-turn voice latency budget.
- **Provider-swap seam**: a `BaseLlmClient` interface with `CloudLlmClient`/`LocalLlmClient`
  implementations selected by config, so pipeline code is provider-agnostic — same shape
  as Exhibit B's "provider-independent model gateway" requirement.
- Automatic retry on LLM 429s inside the client wrapper, not surfaced as a task failure.

---

## 7. Tool-calling, permissioning, sandboxing

- Single-source-of-truth policy evaluator (`evaluate_tool()`) dispatches to built-in-tool
  logic (role-based) vs. custom-tool logic (permission-string based), returns a decision
  object (`allowed`, `requires_approval`, `risk`, `reason`) rather than a bare boolean —
  keeps the *reason* auditable.
- **Provenance check**: any tool call the model self-selected (not explicitly invoked by
  the user) is always denied for destructive/high-risk actions — a direct defense against
  prompt-injection-via-retrieved-content triggering tool calls. Worth copying verbatim as
  a principle for any agent with tool access.
- Destructive-risk tools always require human approval regardless of a stored "safe" flag
  — defense against a stale permission row, not just the live policy check.
- Sandboxed execution: real sandbox (E2B microVM) in prod, falls back to a clearly-logged
  local `exec()` mock in dev when no sandbox credentials are configured — lets local dev
  proceed without cloud sandbox access while making the mock impossible to mistake for prod.
- Human-in-the-loop approval queue: high-risk tool calls persist as pending-approval rows
  instead of auto-executing.

---

## 8. Config & secrets

- `pydantic_settings.BaseSettings`, `extra="ignore"`, custom env-file search across
  multiple candidate paths (handles being invoked from different working directories).
- Process-wide singleton via `@lru_cache` on `get_settings()`, with an explicit
  `reload_settings()` called at the top of every worker task and on worker startup —
  necessary because long-lived worker processes otherwise never pick up `.env` changes.
- Computed settings as `@property` (e.g. derived URLs, resolved timeouts, "is X configured")
  rather than duplicating derivation logic at every call site.
- **Convention worth adopting wholesale**: every non-obvious default value is commented
  with the tradeoff it encodes (e.g. "raised 50→100, trading recall for compute cost"),
  not just what the value is. Settings also carry milestone tags for when a field was
  introduced.

---

## 9. Testing & evals

- Tests live at repo level (`Scrutinize/tests/`), sibling to `backend/app`, not nested
  under it. Split by pytest marker/directory: `unit/`, `integration/`, `system/`,
  `security/`, `evals/`.
- Eval harness: a golden JSONL dataset + a metrics module (Recall@k, MRR, nDCG@k) + a
  pytest wrapper, with results written to `results/<git-sha>.json` — **eval runs are
  versioned by commit SHA for regression tracking over time**, not just pass/fail. Directly
  reusable for CARE AI's memory-retrieval evaluation suite mentioned in Exhibit B §23.
- Security tests (prompt injection, API security, upload security) are a distinct
  marker/CI job, separate from static analysis (Bandit) — both run, neither substitutes
  for the other.

---

## 10. API conventions

- Routes versioned by directory (`api/v1`, `api/v2`, `api/v3`), each with its own
  aggregator `router.py`; legacy unversioned routes coexist rather than being force-migrated.
- Plain `HTTPException(status_code, detail)` raised inline — no global exception-handler
  middleware observed. (Note: Exhibit B specifies a uniform error envelope with error
  families — that's a step up from this pattern, not something to copy as-is.)
- Request/response schemas versioned independently of routes, so a retrieval-quality
  change doesn't force a new API version.

---

## 11. Deployment

- Docker: slim Python base, pre-bakes ML model weights (fastembed BM25) into the image at
  build time so runtime never depends on external model-hub access — same idea applies to
  any embedding/model warm-start.
- One Fly.io app config **per service** (api, worker, qdrant, redis) rather than one
  monolithic deploy — matches Exhibit B's "modular monolith now, split later without
  redesign" goal; this is what that split looks like once you actually do it.
- CI: four parallel jobs (unit, integration — with real Redis/Qdrant service containers,
  system — full docker-compose stack, security — SAST + CVE scan + security-marked tests).
- `Makefile` as the single documented entrypoint for all dev workflows (up, migrate, test
  variants, lint, seed data, reindex), with onboarding steps and two alternative dev paths
  documented at the top of the file itself — lowers onboarding friction for a new engineer
  measurably. Worth copying the *shape* of this Makefile.

---

## 12. Observability

- LangSmith tracing enabled via settings pushed into `os.environ` at config-load time (SDK
  auto-picks-up env vars — avoids threading a tracing client through every call site).
- OpenTelemetry attached to the orchestration layer as an optional hook, not hard-wired.
- Every pipeline run's steps, cost, and outcome are persisted to Postgres (not just sent to
  an external tracer), which is what powers a self-hosted debug/replay UI and doubles as
  input to the run-budget cost governor. **This is the one pattern most directly reusable
  for CARE AI as-is**: Exhibit B needs the same thing for memory-write pipeline runs and
  voice-turn latency debugging — persist run traces to Postgres, don't rely solely on an
  external tracing vendor.
- No Sentry/Datadog/Prometheus found in the sampled code (system-level error tracking and
  uptime alerting, called for in Exhibit B §4.8, isn't yet present here — greenfield for
  the new project either way).

---

## What does *not* transfer

- Burr + Qdrant's document-retrieval data model doesn't map onto CARE AI's memory/graph
  domain — no episodes, no relationship graph, no decay/reflection, no slot-key facts. Don't
  try to bend the v4 pipeline into a memory pipeline; the retry/budget/provider-swap
  *patterns* transfer, the retrieval *code* doesn't.
- The dual-key (`scrutinize_sk_`/`scrutinize_pk_`) project-auth model is specific to
  Scrutinize's B2B-embeddable-search use case; CARE AI's per-user consumer auth (§5.4 of
  Exhibit B) is a simpler, different shape.
- No voice pipeline, no LangGraph, no agent-manifest/versioning system exists here at all —
  those are 100% new build for CARE AI.
