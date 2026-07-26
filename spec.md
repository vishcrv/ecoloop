# spec.md

## Project: Eco-Loop Building Agents ("Eco-Loop")

> Living spec reflecting the **current, implemented** system as of 2026-07-26.
> **Phases 0–2 are built and verified**: live EMS loop, baseline + metrics harness, and the
> MCP tool surface with the FR-2 safety clamp and FR-3 audit trail — all exercised end to end
> by a scripted (non-LLM) client over a full 7-day run. See `docs/architecture.md` for measured
> results. The LLM agent (Phase 3), Tier-2 features and the dashboard remain
> **[PLANNED — NOT BUILT]**.

---

## Stack (actual)

**Simulation bridge is real and verified; everything above it is still planned.** The
`eppy`/BCVTB fallback is no longer needed — the real-time EMS API works.

```
Simulation  : EnergyPlus 26.1.0, driven via the pyenergyplus real-time EMS API  [BUILT]
Protocol    : MCP server via official `mcp` Python SDK (FastMCP)
LLM         : Hosted OSS model w/ function-calling — Llama 3.1 / Qwen2.5 via Groq or Together
              (primary); Ollama-local as fallback for no-internet demo safety
Backend     : Python 3.11+, single monolithic process (no web framework — orchestrator script
              + MCP server, no HTTP layer unless a debug surface is added later)
Database    : SQLite, single file, local
DB Client   : stdlib `sqlite3` (no ORM — schema is small enough not to need one)
Dashboard   : Streamlit, reads directly from the SQLite log
Auth        : none — single-operator local tool, not applicable
Infra       : local venv + EnergyPlus binary on the demo machine; Docker only for judge
              reproducibility, not deployment
```

No Dockerfile, CI config, or repo currently exists. No dependency lockfile yet.

---

## Database Schema (as implemented)

**[PLANNED — NOT BUILT]** — schema below is the design target for Tier 1–2 of
`requirements.md`. All tables use integer autoincrement primary keys (simplest fit for a
single-writer local SQLite file; no distributed-ID need at this scale).

### `runs`
- `run_id` INTEGER PRIMARY KEY AUTOINCREMENT
- `run_type` TEXT — `baseline` | `ai_driven`, NOT NULL
- `idf_file` TEXT — path to the IDF used, NOT NULL
- `weather_file` TEXT — path to the .epw used, NOT NULL
- `started_at` TEXT (ISO timestamp), NOT NULL
- `ended_at` TEXT (ISO timestamp), nullable until run completes
- `notes` TEXT, nullable

> Baseline and AI-driven runs **must** reference identical `idf_file`/`weather_file` inputs —
> enforced at the orchestration-script level (application code), not a DB constraint, since
> SQLite has no cross-row check constraint for this. Flagged as a data-integrity gap to watch.

### `actions`
- `id` INTEGER PRIMARY KEY AUTOINCREMENT
- `run_id` INTEGER — FK → `runs.run_id`, NOT NULL
- `timestamp` TEXT (sim-clock ISO timestamp), NOT NULL
- `zone` TEXT, NOT NULL
- `proposed_setpoint` REAL — what the LLM asked for, NOT NULL
- `final_setpoint` REAL — what was actually written after the FR-2 clamp, NOT NULL
- `was_clamped` INTEGER (boolean 0/1), NOT NULL, default 0
- `reason` TEXT — required LLM one-line justification, NOT NULL (FR-3)
- `energy_delta` REAL, nullable (populated post-hoc once the timestep resolves)
- `comfort_delta` REAL, nullable
- `action_source` TEXT — `llm` | `watchdog_fallback` | `hardcoded` (Tier-0 proof), NOT NULL

### `anomalies` — **[PLANNED — NOT BUILT, Tier 2 / FR-5]**
- `id` INTEGER PRIMARY KEY AUTOINCREMENT
- `run_id` INTEGER — FK → `runs.run_id`, NOT NULL
- `zone` TEXT, NOT NULL
- `detected_at` TEXT (ISO timestamp), NOT NULL
- `description` TEXT, NOT NULL
- `fallback_triggered` INTEGER (boolean 0/1), NOT NULL

### `eplus_errors` — **[PLANNED — NOT BUILT, self-correction gap-closer / FR-6]**
- `id` INTEGER PRIMARY KEY AUTOINCREMENT
- `run_id` INTEGER — FK → `runs.run_id`, NOT NULL
- `timestamp` TEXT (ISO timestamp), NOT NULL
- `error_text` TEXT — raw `.err` file excerpt, NOT NULL
- `proposed_fix` TEXT, nullable
- `applied` INTEGER (boolean 0/1), NOT NULL, default 0

> **Indexes:** none exist yet (no tables exist yet). Planned: index `actions.run_id` and
> `actions.timestamp` together once query volume from the dashboard makes it necessary —
> not needed at single-demo-run scale, don't build ahead of the actual bottleneck.

---

## RBAC Model (as implemented)

**Not applicable — omitted.** Single-operator local demo tool, no user accounts, no
multi-tenant access. If this ever needs multi-user access (e.g. a hosted dashboard for
judges), this section gets added at that point, not before.

---

## API Endpoints (as implemented)

**[PLANNED — NOT BUILT]** — Eco-Loop's "API" is the MCP tool surface the LLM calls, not an
HTTP API. Documented here since it plays the equivalent role in this system.

**MCP server — state & control tools** (Tier 1, FR-1/FR-2)
- `TOOL  get_state(zone?) → JSON snapshot`: zone temp, CO2, PMV, energy draw, occupancy,
  current targets for one zone or all zones.
- `TOOL  set_setpoint(zone, value) → confirmation`: proposes a setpoint. Every call passes
  through the FR-2 Python validator before any write reaches EnergyPlus — reject/clamp
  outside `[min, max]` comfort/safety bounds. This validator runs in the tool handler, not in
  the LLM's control.

**MCP server — signal tools** (Tier 2, FR-4)
- `TOOL  get_grid_signal() → {carbon_intensity, peak_demand_threshold, current_load}`:
  Electricity Maps API if venue has internet, else a mocked day/night curve for carbon;
  peak-demand threshold is a configured constant compared against current aggregate load.

**MCP server — diagnostic tools** (Tier 2/3, FR-5/FR-6/FR-8)
- `TOOL  parse_eplus_errors() → list[{error_text}]`: reads `.err` output, surfaces
  fatal/warning entries. Scoped to syntax/field-level IDF fixes only — not open-ended
  rewriting.
- `TOOL  get_forecast(zone, horizon_hours) → {occupancy_trend, outdoor_temp_trend}` —
  **[PLANNED — NOT BUILT, Tier 3, conditional on time remaining]**.

No authentication on any tool — single local LLM client, single operator, matches the
no-RBAC decision above.

---

## Frontend Pages & Routes (as implemented)

**[PLANNED — NOT BUILT]** — single-page Streamlit app, no routing framework.

- `/` → **Dashboard** (only page): baseline-vs-AI-driven energy comparison chart, comfort
  boundary compliance chart, live/most-recent run's audit-trail table (from `actions`), %
  kWh reduction headline number. No access guard — local tool.

---

## Auth & Onboarding Flow (as implemented)

**Not applicable — omitted.** No accounts, no session/JWT layer, no onboarding. Single
operator runs the orchestrator script and opens the Streamlit dashboard locally.

---

## Non-Functional Notes (actual, not aspirational)

| Area | Current state |
|---|---|
| Rate limiting | Not built. Single local client calling the LLM API — no rate limiter implemented, relies on provider-side limits. |
| Security headers | Not applicable — no HTTP-facing service exists. |
| Error handling | Not built. Design intent (FR-2): malformed/timeout LLM responses must degrade to a safe default, never a silent no-write. Not yet verified in code. |
| DB query performance | Not built. No indexes exist (see Database Schema note); not a concern at single-run demo scale. |
| Concurrency safety | Not built. Single-writer SQLite, single orchestrator process — no concurrent-write scenario expected, not yet stress-tested. |
| Deployment status | Not deployed. Local-only, runs on the presenter's machine for the demo/recording. |
| Testing coverage | None yet. Tier-0 prerequisite run (1 sensor, 1 hardcoded setpoint, multi-day) is the first real validation, not a formal test suite. |
| Latency budget | Undefined. Explicitly deferred until the Tier-0 timing run produces a real per-timestep round-trip number — see `requirements.md` §9. |

---

## Environment Variables (as required by the actual code)

**[PLANNED — NOT BUILT]** — no `.env` files exist yet; this is the target shape.

### Orchestrator / MCP server
```
# LLM provider
LLM_PROVIDER=groq              # groq | together | ollama — required
LLM_MODEL=llama-3.1-70b        # required
LLM_API_KEY=                   # required unless LLM_PROVIDER=ollama
OLLAMA_HOST=http://localhost:11434   # required only if LLM_PROVIDER=ollama

# EnergyPlus
EPLUS_INSTALL_PATH=            # required — path to EnergyPlus install
IDF_PATH=                      # required — base building model
WEATHER_FILE_PATH=             # required — .epw file

# Data / logging
SQLITE_DB_PATH=./ecoloop.db    # optional, defaults to ./ecoloop.db

# Optional signals (Tier 2)
CARBON_API_KEY=                # optional — Electricity Maps; falls back to mocked curve if unset
PEAK_DEMAND_THRESHOLD_KW=      # optional — falls back to a hardcoded constant if unset

# Safety bounds (FR-2 — must be set from the real demo building's profile, not left default)
COMFORT_PMV_MIN=
COMFORT_PMV_MAX=
```

On startup with a missing required variable: **[PLANNED — NOT BUILT]** — intended behavior is
a fail-fast error before the EnergyPlus process launches, not a partial start. Not yet
implemented.

### Dashboard (Streamlit)
```
SQLITE_DB_PATH=./ecoloop.db    # required — must match orchestrator's path to read the same log
```

---

## Divergence From Original Plan (for historical context)

- **Built and exceeds original scope:** none — nothing is built yet.
- **Built as originally scoped:** none — nothing is built yet.
- **Not built:** everything in this spec. No repo, no stub files, no scaffolding exists yet.
  First code to be written is the Tier-0 prerequisite (live EMS loop, 1 sensor → 1 hardcoded
  setpoint) per `requirements.md` §8. This spec should be revisited and updated section-by-
  section as each tier lands, rather than rewritten wholesale at the end.
