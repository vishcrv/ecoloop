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

**[BUILT]** — `ecoloop/db.py`. All tables use integer autoincrement primary keys (simplest fit
for a single-writer local SQLite file; no distributed-ID need at this scale). Two changes from
the original design, both driven by what the code actually needed:

- `actions` splits `proposed_setpoint`/`final_setpoint` into separate cooling and heating
  columns, because the clamp can move the heating side even when only cooling was proposed.
  It also gained `clamp_note`, so the audit row records *why* a value changed.
- a `timeseries` table was added. The dashboard needs the curves, and re-parsing CSVs at render
  time is worse than 3360 rows per run.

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
- `applied_cooling` / `applied_heating` REAL, `applied_note` TEXT, `applied_at` TEXT —
  what EnergyPlus actually received. The decision-time clamp records intent; the
  write-time clamp runs again against the live schedule and can change the pair before
  it reaches the plant, so without these the log can contradict the building.

### `timeseries` — **[BUILT]**
- `id`, `run_id` FK, `sim_time` TEXT, `zone` TEXT
- `zone_temp_c`, `occupants`, `cooling_sp_c`, `heating_sp_c`, `outdoor_temp_c` REAL
- `facility_electricity_j`, `hvac_electricity_j` REAL — HVAC is tracked separately because
  lights and plug loads are ~75% of the bill and dilute any facility-level percentage

### `anomalies` — **[TABLE CREATED, unused until Tier 2 / FR-5]**
- `id` INTEGER PRIMARY KEY AUTOINCREMENT
- `run_id` INTEGER — FK → `runs.run_id`, NOT NULL
- `zone` TEXT, NOT NULL
- `detected_at` TEXT (ISO timestamp), NOT NULL
- `description` TEXT, NOT NULL
- `fallback_triggered` INTEGER (boolean 0/1), NOT NULL

### `eplus_errors` — **[TABLE CREATED, unused until FR-6]**
- `id` INTEGER PRIMARY KEY AUTOINCREMENT
- `run_id` INTEGER — FK → `runs.run_id`, NOT NULL
- `timestamp` TEXT (ISO timestamp), NOT NULL
- `error_text` TEXT — raw `.err` file excerpt, NOT NULL
- `proposed_fix` TEXT, nullable
- `applied` INTEGER (boolean 0/1), NOT NULL, default 0

> **Indexes:** `idx_timeseries_run (run_id, sim_time)` and `idx_actions_run (run_id, timestamp)`
> exist. Added when the tables were created rather than deferred — `timeseries` is the one that
> actually grows (3360 rows/run) and both are the dashboard's only access patterns.

---

## RBAC Model (as implemented)

**Not applicable — omitted.** Single-operator local demo tool, no user accounts, no
multi-tenant access. If this ever needs multi-user access (e.g. a hosted dashboard for
judges), this section gets added at that point, not before.

---

## API Endpoints (as implemented)

Eco-Loop's "API" is the MCP tool surface the LLM calls, not an HTTP API. Served by FastMCP
(`mcp` 1.28.1) over streamable-HTTP on `127.0.0.1:8765`, in a daemon thread inside the
EnergyPlus process.

**MCP server — state & control tools** (Tier 1, FR-1/FR-2) — **[BUILT]**
- `TOOL  get_state(zone?) → JSON snapshot`: sim time, outdoor temp, facility and HVAC
  electricity, and per-zone air temperature, occupancy and current setpoints — plus the
  setpoint bounds and comfort band, so the model can aim inside the envelope rather than
  discover it by being clamped. CO2 and PMV are **not** in the payload (see Divergence).
- `TOOL  set_setpoint(zone, reason, cooling?, heating?) → confirmation`: proposes setpoints.
  Every call passes the FR-2 validator before any write reaches EnergyPlus. `reason` is
  required — a call without one is rejected, not logged blank.
  The tool **stages** the value; the EnergyPlus callback performs the actuator write, so all
  E+ API calls stay on the thread E+ owns. The clamp additionally re-runs at write time on
  every timestep, because a setpoint valid when proposed can collide with a scheduled
  setpoint an hour later.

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
| Error handling | **Partly built.** The clamp rejects malformed/NaN/out-of-range proposals and `safety.safe_default()` exists; the callback swallows and counts agent exceptions so a failing agent can never stop the simulation. LLM timeout handling and consecutive-failure fallback land in Phase 3. |
| DB query performance | Two indexes exist; timeseries inserts are batched at end of run rather than 3360 mid-callback. Not a concern at single-run scale. |
| Concurrency safety | **Built.** Two threads touch shared state (EnergyPlus callback + MCP server); one RLock guards it, and the lock is never held across an agent call or a deadlock would follow. SQLite uses one connection with `check_same_thread=False` behind the same discipline. |
| Deployment status | Not deployed. Local-only, runs on the presenter's machine for the demo/recording. |
| Testing coverage | Three suites, no framework: `test_safety.py` (FR-2 clamp, 169-pair property check), `test_runner.py` (sim clock, baseline never actuates, energy reconciles with E+ to 0.09%), `test_mcp_roundtrip.py` (full 7-day run driven through MCP by a scripted client). |
| Latency budget | **Measured.** Callback overhead 0.0016 ms median; a bare 7-day run is 0.83 s. MCP adds ~30 ms per tool call (845 calls = 25 s). LLM cadence set to 60 simulated minutes → 169 decisions per run. See `docs/architecture.md`. |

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

- **Built and exceeds original scope:** the FR-2 clamp. The design called for bounds checking;
  what shipped also enforces a minimum deadband against the zone's *live* setpoints and re-runs
  at write time on every timestep. Both were forced by a real EnergyPlus fatal error, not added
  speculatively — see `docs/architecture.md`.
- **Built as originally scoped:** live EMS loop, baseline methodology, MCP tool surface,
  SQLite audit trail with a required `reason`.
- **Built differently:** `actions` stores cooling and heating separately rather than one
  setpoint pair; a `timeseries` table was added for the dashboard.
- **Dropped from the `get_state` payload:** CO2 needs a `ZoneAirContaminantBalance` object and a
  generation schedule; PMV needs `Thermal Comfort Model 1 Type = Fanger` on all five `People`
  objects. Neither is in the IDF, and comfort is already scored by temperature band and
  degree-hours, which the baseline satisfies cleanly. Revisit only if time remains after the
  deliverables.
- **Not built yet:** LLM agent (Phase 3), carbon/peak signals (FR-4), watchdog (FR-5),
  EnergyPlus self-correction (FR-6), multi-agent debate (FR-7), pre-conditioning (FR-8),
  Streamlit dashboard.
