# spec.md

## Project: Eco-Loop Building Agents ("Eco-Loop")

> Living spec reflecting the **current, implemented** system as of 2026-07-27.
> **Phases 0–3 are built and verified**: live EMS loop, baseline + metrics harness, the MCP
> tool surface with the FR-2 safety clamp and FR-3 audit trail, the LLM agent with its provider
> layer and degradation path, and the savings dashboard. A full 7-day LLM-driven run completed
> with 85 decisions, zero agent failures and no degradation, delivering **-3.34% total
> electricity and -13.16% HVAC** against an identical baseline. See `docs/guide/07-results.md` for the
> numbers and `docs/guide/04-architecture.md` for how it works. Tier-2 features (FR-4 carbon/peak,
> FR-5 watchdog, FR-6 self-correction) remain **[PLANNED — NOT BUILT]**.
>
> Operator and developer documentation lives in [`docs/guide/`](docs/guide/README.md). This file
> is the system specification; the guide is how to use it.

---

## Stack (actual)

**The whole stack is built.** The `eppy`/BCVTB fallback was never needed — the real-time EMS
API works.

```
Simulation  : EnergyPlus 26.1.0, driven via the pyenergyplus real-time EMS API   [BUILT]
Protocol    : MCP server via official `mcp` Python SDK (FastMCP), streamable-HTTP [BUILT]
LLM         : provider layer over three backends, selected by LLM_PROVIDER        [BUILT]
                openai  — any OpenAI-compatible endpoint (Groq, Together, vLLM)
                gemini  — Google Generative Language API (needs schema conversion)
                ollama  — local, for no-internet demo safety
              Submission run: openai/gpt-oss-120b via Groq.
Backend     : Python 3.11+, single monolithic process (no web framework — the MCP server
              runs in a daemon thread inside the EnergyPlus process)              [BUILT]
Database    : SQLite, single file, local                                         [BUILT]
DB Client   : stdlib `sqlite3` (no ORM — schema is small enough not to need one)
Dashboard   : one self-contained HTML file, inline SVG, no scripts                [BUILT]
Auth        : none — single-operator local tool, not applicable
Infra       : local venv + EnergyPlus binary; no Docker
```

**Dashboard diverged from the plan.** Streamlit was specified and dropped: a dashboard that
needs a server running is a liability in a three-minute demo and cannot be committed as
evidence. `ecoloop/dashboard.py` writes one HTML file with inline SVG, no external requests,
and it ships in the repository at `runs/ai_7day/dashboard.html`.

Dependencies: `mcp`, `python-dotenv`, `httpx`, `truststore`. No Dockerfile, no CI config, no
lockfile. Git repository exists.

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

## Frontend (as implemented)

**[BUILT]** — no app, no routing, no server. `ecoloop/dashboard.py` writes a single
self-contained HTML file with inline SVG:

- four headline cards: total kWh saved %, HVAC kWh saved %, comfort violations, peak demand
- cumulative building electricity, baseline against AI
- HVAC electricity per hour, baseline against AI
- zone temperature against a shaded comfort band
- the full decision log from `actions`, with each `reason` and clamped rows highlighted

```
python main.py dashboard runs/ai_7day --against runs/baseline
```

Charts are hand-drawn polylines. Three lines and two axes did not justify a plotting
dependency, and a strict no-external-requests page is worth more as committed evidence.

---

## Auth & Onboarding Flow (as implemented)

**Not applicable — omitted.** No accounts, no session/JWT layer, no onboarding. Single
operator runs the orchestrator script and opens the Streamlit dashboard locally.

---

## Non-Functional Notes (actual, not aspirational)

| Area | Current state |
|---|---|
| Rate limiting | **Built, and load-bearing.** Free tiers meter this loop hard and a run makes 85–169 decisions, so 429 is the normal case rather than a fault. `_post_retrying` wraps every provider call, retrying up to 6 times on the delay the provider states (a `retry-after` header, Gemini's `RetryInfo`, or Groq's prose). `LLM_MIN_INTERVAL_S` paces requests so a request is not spent discovering the window is shut. Without this, three consecutive rate limits tripped three-strikes and degraded a run that had nothing wrong with it. |
| Security headers | Not applicable — no HTTP-facing service exists. |
| Error handling | **Built.** The clamp rejects malformed/NaN/out-of-range proposals. Every agent failure stages the safe default rather than leaving the last setpoint latched, tagged `action_source='fallback'`. `LLM_TIMEOUT_S` bounds connect and read. Three consecutive failures stop calling the provider and hand control to rules for the remainder. A blank `reason` is dropped before it reaches the tool. A decision made entirely of holds counts as a decision, not a failure. 15 checks in `tests/test_degradation.py`. |
| DB query performance | Two indexes exist; timeseries inserts are batched at end of run rather than 3360 mid-callback. Not a concern at single-run scale. |
| Concurrency safety | **Built.** Two threads touch shared state (EnergyPlus callback + MCP server); one RLock guards it, and the lock is never held across an agent call or a deadlock would follow. SQLite uses one connection with `check_same_thread=False` behind the same discipline. |
| Deployment status | Not deployed. Local-only, runs on the presenter's machine for the demo/recording. |
| Testing coverage | Five suites, no framework, each a standalone script of asserts: `test_safety.py` (FR-2 clamp, 169-pair property check), `test_runner.py` (sim clock, baseline never actuates, energy reconciles with E+ to 0.09%, actuator latch), `test_mcp_roundtrip.py` (full 7-day run through MCP, scripted client), `test_degradation.py` (15 failure-path checks, no LLM needed), `test_config_and_audit.py` (config is single-sourced, deltas backfilled). The baseline figure of 920.23 kWh is asserted and has held through every refactor. |
| Latency budget | **Measured.** Callback 0.0016 ms median; a bare 7-day run is 0.83 s. MCP adds ~30 ms per tool call. Model latency is the entire budget: ~1.4 s for gpt-oss-120b, ~1.0 s for llama-3.3-70b, ~19.9 s for gemini-flash-latest. Reported latency excludes deliberate rate-limit waiting, which is reported separately as `rate_limit_wait_s`. **Cadence is set by token quota, not preference**: at ~1770 tokens per decision, a 169-decision hourly run costs ~299K tokens, which no free tier covers with a capable model. The submission run uses a 2-hour cadence, 85 decisions, ~150K tokens. |

---

## Environment Variables (as required by the actual code)

**[BUILT]** — read once in `ecoloop/config.py`. Nothing re-declares a constant at its point of
use, and `test_env_actually_drives_config` asserts an override reaches the comfort band and the
setpoint envelope. Copy `.env.example` to `.env`. Full reference: [`docs/guide/03-configuration.md`](docs/guide/03-configuration.md).

```ini
# --- required ---
EPLUS_INSTALL_PATH=            # directory CONTAINING pyenergyplus/ — not a pip package
IDF_PATH=models/base.idf
WEATHER_FILE_PATH=models/weather.epw

# --- LLM provider ---
LLM_PROVIDER=openai            # openai | gemini | ollama
LLM_MODEL=llama-3.3-70b-versatile
LLM_BASE_URL=https://api.groq.com/openai/v1   # openai provider only
LLM_API_KEY=                   # required unless LLM_PROVIDER=ollama
OLLAMA_HOST=http://localhost:11434
LLM_TIMEOUT_S=60               # bounds connect and read on every call
LLM_MIN_INTERVAL_S=9           # pacing floor, set from the provider's per-minute limit
LLM_CADENCE_MINUTES=60         # simulated minutes between decisions

# --- building model ---
ZONES=SPACE1-1,SPACE2-1,SPACE3-1,SPACE4-1,SPACE5-1
COOL_SETPOINT_SCHEDULE=Clg-SetP-Sch
HEAT_SETPOINT_SCHEDULE=Htg-SetP-Sch

# --- comfort band, scored on zone temperature during occupied hours ---
COMFORT_TEMP_MIN_C=21.0
COMFORT_TEMP_MAX_C=25.0

# --- setpoint envelope, distinct from the comfort band (FR-2) ---
SETPOINT_COOL_MIN_C=22.5       # must be >= COMFORT_TEMP_MIN_C + MIN_DEADBAND_C
SETPOINT_COOL_MAX_C=25.0
SETPOINT_HEAT_MIN_C=20.0
SETPOINT_HEAT_MAX_C=23.0
MIN_DEADBAND_C=1.5
SAFE_COOL_C=23.9               # fallback pair = the baseline schedule's own occupied values
SAFE_HEAT_C=22.2

# --- storage and diagnostics ---
SQLITE_DB_PATH=./ecoloop.db
MCP_PORT=8765
ECOLOOP_VERBOSE=               # 1 prints payload, tool calls and every actuator write
```

**PMV bounds were dropped.** The original spec listed `COMFORT_PMV_MIN`/`MAX`. PMV needs
`Thermal Comfort Model 1 Type = Fanger` on all five `People` objects, which the IDF does not
have. Comfort is scored by temperature band and degree-hours instead, which the baseline
satisfies with zero violations.

**Carbon and peak variables are not read by any code** and are therefore not listed. They
return when FR-4 is built.

On startup with a missing required variable: **[BUILT]** — `require()` raises before EnergyPlus
launches, naming the variable, rather than failing partway through a run.

> `.env` must be UTF-8 **without a BOM**. PowerShell's `Set-Content -Encoding utf8` writes one,
> which makes the first variable in the file parse as `﻿EPLUS_INSTALL_PATH` and appear
> missing.

---

## Divergence From Original Plan (for historical context)

- **Built and exceeds original scope:** the FR-2 clamp. The design called for bounds checking;
  what shipped also enforces a minimum deadband against the zone's *live* setpoints and re-runs
  at write time on every timestep. Both were forced by a real EnergyPlus fatal error, not added
  speculatively — see `docs/project/phase-record.md`.
- **Built as originally scoped:** live EMS loop, baseline methodology, MCP tool surface,
  SQLite audit trail with a required `reason`.
- **Built differently:** `actions` stores cooling and heating separately rather than one
  setpoint pair; a `timeseries` table was added for the dashboard.
- **Dropped from the `get_state` payload:** CO2 needs a `ZoneAirContaminantBalance` object and a
  generation schedule; PMV needs `Thermal Comfort Model 1 Type = Fanger` on all five `People`
  objects. Neither is in the IDF, and comfort is already scored by temperature band and
  degree-hours, which the baseline satisfies cleanly. Revisit only if time remains after the
  deliverables.
- **Built, and the reason the result exists:** the prompt. Not in the original plan as a
  design surface at all, but the first live run produced a bad policy with zero clamps, and the
  cause was entirely prompt-side. The prompt now states which direction saves energy before
  anything else, and the payload carries a `you_set` column so the model can see its own
  previous move. Two tests assert those properties. See `docs/guide/07-results.md`.
- **Built differently from the plan:** the dashboard is one self-contained HTML file rather
  than a Streamlit app, for the reason given under Stack.
- **Built beyond the plan:** `main.py replay` re-renders a finished run's decision loop from the
  audit trail, making the loop demonstrable without provider quota; `main.py actions` prints
  the audit trail without needing a `sqlite3` CLI.
- **Not built:** carbon/peak signals (FR-4), watchdog (FR-5), EnergyPlus self-correction
  (FR-6), multi-agent debate (FR-7), pre-conditioning (FR-8). The `anomalies` and
  `eplus_errors` tables and the `watchdog_fallback` action source are reserved for them.
- **Known open item:** deliverable 2 of the problem statement asks for "modified versions
  generated during runtime evaluation". Eco-Loop actuates setpoints live rather than emitting
  modified IDFs, so this is not satisfied as literally worded. Either FR-6 or an effective
  per-run IDF export would close it.
