# Eco-Loop — Implementation Plan (phase by phase)

Target: hackathon submission. Budget assumed **~36h wall clock**, solo.
Source of truth: `requirements.md` (what) + `spec.md` (shape). This file is **how and in what order**.

Rule for every phase: **it is not done until its exit check runs and passes.** Commit at each
green exit check — that's the recovery point.

---

## 0. Decisions made up front (so phases don't stall on them)

These are the calls I'd make now rather than discover at hour 20. Each is reversible; the
reason is what matters.

| Question | Decision | Why |
|---|---|---|
| LLM in the per-timestep hot path? | **No.** LLM runs on a *supervisory cadence* (default: once per simulated hour), a deterministic controller applies the last decision on every timestep in between. | E+ callbacks are **synchronous** — the sim clock blocks while your Python runs. 15-min timesteps × 7 days = 672 LLM calls at ~1.5s = 17min of stall, plus 672× the token cost, plus 672 chances to crash. Hourly = 168 calls. This is also how real supervisory control works, so it's honest, not a dodge. **Cadence is a config knob, not a constant** (`LLM_CADENCE_MINUTES`) — Phase 0's timing number sets its real value. |
| Process topology | **One process.** FastMCP server on `127.0.0.1` in a background thread; E+ runs in the main thread; both read/write one module-level state singleton. | `requirements.md` §6 says monolith, one log stream. The MCP server can't own the E+ handle (E+ owns the main thread), so shared state is the only sane bridge. |
| Is that "really MCP"? | Yes — real `mcp` SDK server, real client session, real tool schemas over HTTP. Just not a separate OS process. | Satisfies the problem statement literally. A separate process would need IPC back to E+ anyway, which is the same singleton with extra failure modes. |
| Baseline | Same script, `--mode baseline`: callbacks still registered, still log state, **just never write a setpoint**. E+'s native schedules run the building. | Guarantees identical IDF/EPW/occupancy (`requirements.md` §5). Any other baseline invites "you compared two different buildings." |
| Building model | E+ bundled `ExampleFiles/5ZoneAirCooled.idf` + `USA_IL_Chicago-OHare.716600_TMY3.epw`. | 5 zones, dual-setpoint thermostats driven by `Schedule:Compact` — actuatable with zero structural IDF surgery. Chicago has both heating and cooling load in one week, so savings aren't a one-mode fluke. |
| Sim horizon | 7 days, Jan or Jul. Pick **one** shoulder-season week if time allows (both modes active). | Multi-day per Tier-0. 7 days ≈ 168 LLM calls ≈ manageable cost and runtime. |
| Comfort metric | E+ Fanger PMV if the `People` object edit works in ≤20 min; else **temp-band deviation** (°C·hours outside `[T_min, T_max]` during occupied hours). | PMV needs `Thermal Comfort Model 1 Type = Fanger` on each People object + a `Comfort` output var. Usually a 5-line IDF edit. If it fights back, band-deviation is defensible and the clamp (FR-2) is on temperature anyway. Timebox it. |
| CO2 in `get_state` | Only if `ZoneAirContaminantBalance` drops in cleanly. Otherwise report occupancy + a note. | `spec.md` lists CO2 in the payload, but it needs a contaminant-balance object and a CO2 generation schedule. Nice-to-have; don't let it block Phase 2. |

---

## Repo layout (final shape — build it incrementally, don't scaffold ahead)

```
ecoloop/
  __init__.py
  state.py         # the shared singleton: latest sensor snapshot + pending setpoints
  runner.py        # E+ process launch + callback registration + main loop  (Phase 0,1)
  handles.py       # sensor/actuator handle resolution, warmup-safe            (Phase 0)
  safety.py        # FR-2 validator/clamp — pure functions, no I/O             (Phase 2)
  db.py            # sqlite3 schema + insert helpers                           (Phase 2)
  mcp_server.py    # FastMCP tools: get_state, set_setpoint, ...               (Phase 2)
  agent.py         # LLM client, MCP session, prompt, cadence, degradation     (Phase 3)
  signals.py       # carbon + peak demand (FR-4)                               (Phase 4)
  watchdog.py      # FR-5 stuck-actuator detection                             (Phase 4)
  eplus_errors.py  # FR-6 .err parsing + narrow IDF fix application            (Phase 4)
  metrics.py       # kWh + comfort aggregation from run output                 (Phase 1)
dashboard.py       # Streamlit                                                 (Phase 5)
models/            # base .idf, runtime-modified .idf, .epw
runs/              # per-run E+ output dirs (gitignored except the kept demo pair)
tests/             # one small test_*.py per non-trivial module
docs/              # requirements, spec, this plan, architecture.md
main.py            # CLI entry: --mode baseline|ai --days 7 --start 07-01
ecoloop.db
.env
```

---

## Phase 0 — Environment + Tier-0 live loop proof  ·  ✅ **DONE** (measured: `docs/architecture.md`)

> Landed in ~1h, not 4–6. All exit checks pass. Headline: **a 7-day run costs 0.83 s wall clock
> and 0.0016 ms median per callback** — the simulation is free, so LLM latency is the entire
> budget. Cadence set to 60 sim-minutes (168 calls/run ≈ 4 min). Three defects found and worked
> around: shared thermostat schedule (use the per-zone `Zone Temperature Control` actuator),
> `Electricity:Facility` unresolvable in E+ 26.1.0 (sum its three constituents), and variables
> reporting per HVAC sub-timestep while meters accumulate per zone timestep (use meters; derive
> the clock label from `zone_time_step_number()`). Energy reconciles to E+'s own report at 0.13%.

### Original plan for this phase, kept for the record

This phase exists to produce **one number**: real per-timestep callback round-trip time. Every
later cadence/latency decision is downstream of it. Do not skip ahead because it "looks easy."

### 0.1 Install & verify EnergyPlus
- Install EnergyPlus (9.6+ / 22.x+ — must ship `pyenergyplus`). Default Windows path
  `C:\EnergyPlusV<ver>`.
- `pyenergyplus` is **not on PyPI**. Either add `EPLUS_INSTALL_PATH` to `sys.path`, or set
  `PYTHONPATH`. Verify: `python -c "import sys; sys.path.insert(0,r'C:\EnergyPlusV24-1-0'); from pyenergyplus.api import EnergyPlusAPI; print(EnergyPlusAPI().api_version())"`
- Python 3.13 is installed locally; **check E+'s bundled API supports it**. If it errors,
  create the venv on 3.11 — do not fight this, just downgrade the venv.
- Copy `5ZoneAirCooled.idf` + Chicago `.epw` into `models/`.
- Run it once from the CLI, no Python API, confirm it completes and writes `.err` + `eplusout.csv`.

**Exit check:** `energyplus -w models/chicago.epw -d runs/smoke models/base.idf` exits 0, `.err`
ends with `EnergyPlus Completed Successfully`.

### 0.2 Edit the IDF for a multi-day run + the outputs we need
- Replace design-day-only sizing run with a real `RunPeriod` (7 days).
- `Timestep` = 4 (15-min). Higher = more callbacks = slower, no benefit here.
- Add `Output:Variable` entries: `Zone Mean Air Temperature`, `Zone Air Terminal...` as needed,
  `Site Outdoor Air Drybulb Temperature`.
- Add `Output:Meter,Electricity:Facility,Timestep;` — **this is the savings number**, don't
  forget it.
- PMV attempt (timeboxed 20 min): set `Thermal Comfort Model 1 Type = Fanger` on each `People`
  object, add `Output:Variable, *, Zone Thermal Comfort Fanger Model PMV, Timestep;`.
- Save as `models/base.idf`. **This file is now frozen** — both runs use it byte-identical.

**Exit check:** re-run; `.err` still successful; `eplusout.csv` has 7 days × 96 rows and a
non-zero `Electricity:Facility` column.

### 0.3 The callback loop, no LLM
- `runner.py`: instantiate `EnergyPlusAPI`, `state = api.state_manager.new_state()`,
  register `api.runtime.callback_end_zone_timestep_after_zone_reporting(state, cb)`,
  then `api.runtime.run_energyplus(state, [...])`.
- **Handle resolution is the classic trap.** Handles are invalid until the data is ready.
  Inside the callback, guard with `api.exchange.api_data_fully_ready(state)` and resolve
  handles **once**, caching them in a module global. Also skip work while
  `api.exchange.warmup_flag(state)` is true — warmup timesteps are not real time.
- Sensors: `get_variable_handle(state, "Zone Mean Air Temperature", "SPACE1-1")` etc.
  Meter: `get_meter_handle(state, "Electricity:Facility")`.
- Actuator: `get_actuator_handle(state, "Schedule:Compact", "Schedule Value", "CLGSETP_SCH")`.
  Confirm the exact schedule names by grepping the IDF for `ThermostatSetpoint:DualSetpoint`.
- The Tier-0 control law: **hardcoded** — if zone temp > 24 °C, write cooling setpoint 23; else
  write 26. One zone. No LLM, no MCP, no DB.
- Print every timestep: sim time, temp, setpoint written, and **`time.perf_counter()` delta
  across the callback body**.

**Exit check (the whole point of Phase 0):**
- Full 7-day run completes without crashing.
- Console shows the setpoint actually changing **and** zone temp visibly responding to it
  (if temp ignores your writes, the actuator handle is wrong — fix before proceeding).
- Record: median callback time, total wall-clock for 7 sim days.

### 0.4 Set the latency budget (`requirements.md` §9)
From 0.3's numbers, write down in `docs/architecture.md`:
- `T_cb` = median empty-callback cost.
- `N_timesteps` = 672.
- Budget: **LLM cadence such that total added stall ≤ ~5 min for a 7-day run.** With a ~1.5–2s
  Groq round-trip, hourly (168 calls) ≈ 4–6 min. If measured latency is worse, drop to every
  2 sim-hours. Write the chosen `LLM_CADENCE_MINUTES` into `.env` **now**.
- This number is also the Tier-3 gate: if a single call is already >3s, FR-7 (3 sequential
  calls) is off the table — say so in the doc and stop planning for it.

> **Kill-switch:** if the real-time EMS API is still not writing setpoints after ~6h, fall back
> per `requirements.md` §6 to a segmented-run approach (run E+ in N one-day chunks, LLM edits
> the IDF between chunks via `eppy`). Weaker story, but it ships. Decide at hour 6, not hour 20.

**Commit:** `phase-0: live EMS loop, hardcoded setpoint, 7-day run, timed`

---

## Phase 1 — Baseline + metrics harness  ·  target 2h

Lock the comparison *before* the AI exists, so there's no temptation to tune the baseline.

### 1.1 `--mode` flag
- `main.py --mode baseline|ai --days 7`. In `baseline` mode the callback runs, reads sensors,
  logs to SQLite — but **never calls the actuator**. E+ native schedules control the building.
- Same output dir convention: `runs/<mode>_<timestamp>/`.

### 1.2 `metrics.py`
- Parse `eplusout.csv` (or use `api.exchange` meter reads accumulated live — simpler: read the
  meter each timestep into the DB, sum at the end).
- Compute: total kWh (`Electricity:Facility` J → kWh, ÷3.6e6), peak demand kW, comfort
  violation °C·h during occupied hours, PMV min/max/% in `[-0.5, 0.5]` if PMV works.
- `compare(baseline_run_id, ai_run_id) → {kwh_delta, pct_reduction, comfort_delta}`.

### 1.3 Run and keep the baseline
- Run baseline once, keep the output dir + `run_id`. This is the reference for the rest of the
  hackathon; don't re-run it casually.

**Exit check:** `python -m ecoloop.metrics --run 1` prints total kWh and comfort hours for the
baseline run. Sanity: a 7-day 5-zone office should be O(100s–1000s) kWh, not 0.4 and not 10⁶.
If the number is absurd, the meter unit conversion is wrong — fix now, not after the AI run.

**Commit:** `phase-1: baseline run + metrics`

---

## Phase 2 — MCP server, safety clamp, audit trail (FR-1/2/3)  ·  target 6h  ·  **Tier 1**

Still **no LLM**. Prove the whole plumbing with a scripted fake client first — debugging MCP
and LLM nondeterminism simultaneously is how you lose a night.

### 2.1 `state.py` — the shared snapshot
- Single module-level dataclass instance, written by the E+ callback, read by MCP tools.
- Fields: `sim_time`, per-zone `{temp, pmv, occupancy, current_setpoint}`, `facility_power_w`,
  `targets`, `run_id`.
- Guard with a `threading.Lock` — the MCP server thread reads while E+ thread writes.
  `# ponytail: one global lock; per-zone locks if it ever contends, which at 4 reads/hour it won't.`

### 2.2 `safety.py` — FR-2, pure and testable
```
clamp(zone, proposed) -> (final, was_clamped, note)
```
- Bounds from `.env` per zone type (`SETPOINT_COOL_MIN/MAX`, `SETPOINT_HEAT_MIN/MAX`).
- Rejects non-numeric, NaN, None, out-of-range → clamps to nearest bound.
- **Also the degradation path:** `safe_default(zone)` returns the baseline schedule value, used
  when the LLM fails/times out/returns garbage. Never "no write happened silently."
- Zero I/O in this module → trivially unit-testable.

**Exit check:** `tests/test_safety.py` — asserts on out-of-range high/low, `None`, `"twenty"`,
`float('nan')`, and in-range passthrough. This one is non-negotiable; it's the 20% comfort score.

### 2.3 `db.py` — FR-3
- `sqlite3`, schema exactly as `spec.md` (`runs`, `actions`, `anomalies`, `eplus_errors`).
- Add a `timeseries` table too (`run_id, sim_time, zone, temp, pmv, power_w`) — the dashboard
  needs the curves, and re-parsing CSVs at render time is worse.
- `reason` is `NOT NULL` — enforce it at the tool boundary, so a reasonless LLM call is a
  rejected call, not a silently blank row.
- `check_same_thread=False` + one connection guarded by the same lock discipline.

### 2.4 `mcp_server.py` — FastMCP
- Tools:
  - `get_state(zone: str | None) -> dict` — snapshot from `state.py`, incl. targets and bounds.
  - `set_setpoint(zone: str, value: float, reason: str) -> dict` — runs `clamp()`, stages the
    result into `state.pending_setpoints`, writes the `actions` row, returns
    `{final, was_clamped, note}` so the LLM *sees* it got clamped.
- **The E+ callback, not the tool, performs the actual actuator write** — the tool only stages.
  This keeps all E+ API calls on the thread E+ owns.
- Run with `mcp.run(transport="streamable-http", port=8765)` in a daemon thread from `main.py`.

**Exit check:** `tests/test_mcp_roundtrip.py` — a scripted MCP client (no LLM) connects,
calls `get_state`, calls `set_setpoint("SPACE1-1", 99, "test")`, asserts the returned value is
clamped to max, asserts an `actions` row exists with `was_clamped=1`. Then a full 7-day run with
a **scripted** controller driving the MCP tools end-to-end, no crash.

**Commit:** `phase-2: MCP tools + safety clamp + audit trail, scripted client`

---

## Phase 3 — The LLM agent (FR-1) + first real AI run  ·  target 6h  ·  **Tier 1 complete**

### 3.1 `agent.py`
- Provider abstraction is **two functions, not a class hierarchy**: Groq/Together via the
  OpenAI-compatible SDK, Ollama via its own endpoint. Same tool-schema shape.
- Connects to the local MCP server as a client, pulls the tool list, converts to the provider's
  function-calling schema. (Don't hand-write the schemas twice — derive from MCP's `list_tools`.)
- One decision = one call with tools; execute returned tool calls; feed results back; stop after
  ≤2 tool rounds (a supervisor doesn't need a long agent loop, and each round is latency).

### 3.2 Prompt (this is 15% of the score — write it deliberately)
System prompt states, explicitly:
- Role: building supervisory controller for a 5-zone office.
- **Hard bounds** as instructions (FR-1): "cooling setpoint must stay within [22, 27] °C" etc.
  Plus: "these are enforced by a validator regardless; a clamp means you proposed badly."
- Objectives in priority order: comfort during occupied hours > energy > carbon/peak.
- The building's thermal mass exists — precooling is allowed and encouraged.
- Output contract: **must** call `set_setpoint` with a one-line `reason`, or explicitly call
  nothing and say why.
- Keep the state payload compact — it's sent 168 times. Round floats to 1dp, drop unchanged
  fields. (This is the "handling lengthy simulation logs" answer for the architecture doc.)

### 3.3 Degradation (FR-2 second half, NFR robustness — 30% of the score)
Wrap the whole LLM call in one place:
- Hard `timeout` (≤ 2× measured median). On timeout/exception/malformed-JSON/missing-`reason`:
  log the failure, apply the **last valid setpoint** (or `safe_default`), tag the action
  `action_source='fallback'`, and **continue the simulation**. Never re-raise into E+'s callback
  — an exception there kills the run.
- Count consecutive failures; after 3, switch that run to rule-based for the remainder and log
  it loudly. Better a completed degraded run than a crashed clever one.

### 3.4 Cadence wiring
- Callback: every timestep applies `state.pending_setpoints` to actuators + logs `timeseries`.
  Every `LLM_CADENCE_MINUTES` of sim time, additionally invoke the agent.

**Exit checks:**
1. `tests/test_agent_degradation.py` — monkeypatch the LLM call to raise / return `"{{{"` /
   hang; assert the loop still produces a valid write and tags it `fallback`. (Robustness score
   lives here.)
2. **Full 7-day AI run completes.** Then `compare(baseline, ai)` prints a % kWh number.
3. Read 10 random `reason` rows out loud. If they're generic ("optimizing energy"), the prompt
   needs the state payload made more specific — this is what the video shows.

> If % reduction is **negative or ~0**: don't panic and don't fake it. Most likely causes, in
> order: (a) LLM has no incentive signal — it doesn't know the current power draw trend;
> (b) setpoints are being clamped to the baseline values so nothing changes; (c) cadence too
> slow to exploit precooling. Check the `actions` table for `was_clamped` rate first — that
> diagnoses (b) in ten seconds. Widening the deadband during unoccupied hours is the single
> highest-yield prompt change.

**Commit:** `phase-3: LLM closed loop, 7-day AI run, first savings number` ← **this is a
submittable state.** Everything after is upside.

---

## Phase 4 — Tier 2: carbon/peak, watchdog, self-correction  ·  target 5h

Gate: only start if Phase 3 is green and committed. Each item independently shippable — do them
in this order and stop wherever time runs out.

### 4.1 FR-4 — grid signal (~1h)
- `signals.py`: `get_grid_signal() → {carbon_intensity_gco2_kwh, peak_threshold_kw, current_load_kw}`.
- Carbon: Electricity Maps if `CARBON_API_KEY` set, else a **mocked day/night sinusoid** (low
  overnight, peak 17:00–21:00). Mock is the default — don't make the demo depend on venue wifi.
- Peak: `PEAK_DEMAND_THRESHOLD_KW` from `.env`, compared against live facility power from
  `state`. Closes gap-closer #1 from `requirements.md` §2.
- Fold both into `get_state`'s payload + one prompt paragraph: prefer precooling into low-carbon
  sub-peak windows.
- **Exit check:** an AI run where the `actions` log shows at least one `reason` explicitly citing
  carbon or peak. That's the demo screenshot.

### 4.2 FR-5 — fault watchdog (~1.5h)
- `watchdog.py`: rolling deque of last N (=8, i.e. 2h) `(setpoint, temp)` per zone. If setpoint
  moved >1 °C and |Δtemp| < 0.2 °C across the window → flag.
- On flag: write `anomalies` row, force that zone to rule-based for the rest of the run, and
  **exclude it from the AI savings claim** (metrics must respect this — add a `zones_excluded`
  field to the comparison output; the honesty is worth more than the extra percent).
- **Exit check:** `tests/test_watchdog.py` with a synthetic stuck series → asserts flag fires;
  and a responsive series → asserts it doesn't (false-positive check matters more).

### 4.3 FR-6 — EnergyPlus self-correction (~2h) — gap-closer #2
- `eplus_errors.py`: `parse_eplus_errors(run_dir) → [{severity, text, object_hint}]` — regex the
  `.err` for `** Severe **` / `** Fatal **` / `** Warning **`, return the **last 20 severe+**
  only (log-volume management, and another line for the architecture doc).
- MCP tool `propose_idf_fix(error_text) → {object, field, old, new}` — LLM proposes; a Python
  applier accepts **only** a field-value change on an existing object (regex-anchored on the
  object name), rewrites to `models/runtime_modified_<n>.idf`, never edits the base in place.
  Anything structural → rejected with a reason. Tight scope per `requirements.md` FR-6.
- **Demo it deliberately:** keep a `models/broken.idf` with one deliberately bad field
  (e.g. a setpoint schedule value of `999`). Run → fatal → LLM reads `.err` → proposes → applier
  writes fixed IDF → re-run succeeds. That's a 25-second video segment and it's the whole
  "without human code modification" requirement, visibly.
- Also satisfies deliverable #2 (base + runtime-modified `.idf` files) concretely.
- **Exit check:** the broken→fixed→succeeds cycle runs end to end with no human edit.

**Commit after each sub-phase.**

---

## Phase 5 — Dashboard  ·  target 3h  ·  **not optional, not leftover time**

`dashboard.py`, Streamlit, reads `ecoloop.db` only. One page (`spec.md`).

- **Headline:** `% kWh reduction` as a big metric + absolute kWh both runs. Nothing else
  competes for the top of the page — it's 25% of the score.
- Chart 1: facility power over time, baseline vs AI overlaid (from `timeseries`).
- Chart 2: comfort — zone temp with the `[min,max]` band shaded, both runs. Plus a
  "violations: 0" callout. This is the "did you save energy by freezing people" answer.
- Chart 3: setpoint trace + carbon intensity overlay (shows the shifting behaviour).
- Table: `actions` — timestamp, zone, proposed → final, `was_clamped`, `reason`. Filterable.
  This table *is* the explainability deliverable; make the `reason` column wide.
- Anomalies + eplus_errors as small expanders below.
- `st.cache_data` on the queries so it isn't re-reading SQLite on every widget touch.

**Exit check:** open it cold on the demo machine with only `ecoloop.db` present; every chart
renders with real data, no exceptions, no empty states.

**Commit:** `phase-5: dashboard`

---

## Phase 6 — Tier 3, conditional  ·  target 3h  ·  **only if ≥8h remain after Phase 5**

Hard gate: Phase 0's latency number must allow it. If a single LLM call is >3s, skip 6.1 and say
why in the architecture doc — a stated, reasoned "we didn't build this because latency" scores
better than a half-built one that stalls the demo.

- **6.1 FR-7 multi-agent debate:** comfort-agent → energy-agent → arbiter, 3 sequential calls,
  fires **only** when |proposed − current| > 2 °C or every 6th supervisory tick. Rate limit is
  the feature, not a caveat. Log all three positions into `actions.reason` (arbiter's decision +
  a one-line summary of the disagreement) — great video material.
- **6.2 FR-8 pre-conditioning:** `get_forecast(zone, horizon_hours)` reading the next 2h from the
  IDF occupancy schedule + outdoor temp forecast (cheat legitimately: read ahead in the `.epw`,
  it's a known weather file — state this in the doc). Prompt may precool ahead of arrivals.

Either can be cut at any point without touching Phases 0–5.

---

## Phase 7 — Deliverables  ·  target 5h  ·  **budget these hours explicitly**

Start this at **T-6h regardless of build state.** A 70%-built system with all five deliverables
outscores a 100%-built system with three.

### 7.1 `docs/architecture.md` (deliverable #4 — must cover exactly four things)
1. **Tool-calling architecture** — diagram: E+ callback ↔ state singleton ↔ FastMCP ↔ LLM.
   Explain why the tool stages and the callback writes.
2. **Prompt strategy** — the system prompt verbatim, bounds-as-instructions, the payload
   compaction, the clamp-feedback loop (LLM is told when it was clamped).
3. **Latency management** — Phase 0's measured numbers, the supervisory-cadence decision and its
   arithmetic, the timeout + 3-strikes degradation, why Tier 3 was/wasn't gated in.
4. **Lengthy simulation log handling** — `.err` truncated to last-20-severe, timeseries to SQLite
   rather than into the prompt, rounded/diffed state payload.
   Plus: baseline methodology (§5), and a "future work" section naming layers 8/9/10 —
   free ambition credit per `requirements.md` §2.

### 7.2 Demo video (deliverable #5, ≤3 min) — script it, don't improvise
- 0:00–0:20 problem + architecture diagram, one sentence.
- 0:20–1:20 **live loop**: split screen — terminal streaming `[sim-time] zone temps → LLM reason
  → setpoint written` next to the E+ output. Judges must *see* data moving both ways. This is
  the single highest-weighted 60 seconds.
- 1:20–1:50 the self-correction demo (Phase 4.3 broken→fixed).
- 1:50–2:40 dashboard: % reduction headline, comfort band with zero violations, audit table.
- 2:40–3:00 what's next (layers 9/10).
- Record with the *pre-run* database so nothing depends on a live 7-day run finishing on camera.

### 7.3 Slide deck — per provided template. Reuse the architecture diagram and the two dashboard
charts. Do not make new art.

### 7.4 Submission hygiene
- README: 5-line quickstart that actually works from a clean clone (test it — `pip install -r`,
  set `.env`, `python main.py --mode baseline`, `--mode ai`, `streamlit run dashboard.py`).
- `models/`: base `.idf` **and** runtime-modified `.idf`s committed (deliverable #2).
- Commit `ecoloop.db` with the demo runs — judges may not run anything; the dashboard must open
  with data.
- Everything as PDF/ZIP per portal rules. Convert the two markdown docs to PDF.
- Push the repo, verify the URL works logged-out.

---

## Schedule (36h skeleton — replace with real numbers after Phase 0)

| Hours | Phase | Ship state if you stop here |
|---|---|---|
| 0–6 | 0 | Nothing submittable |
| 6–8 | 1 | Nothing submittable |
| 8–14 | 2 | Nothing submittable |
| 14–20 | 3 | **Submittable** — Tier 1 complete, real savings number |
| 20–25 | 4 | Tier 2, hits the "self-correction" language directly |
| 25–28 | 5 | Dashboard = 25% + 10% of score |
| 28–31 | 6 | Tier 3 upside |
| 31–36 | 7 | All deliverables |

If behind at hour 20: **skip Phase 6 entirely and cut Phase 4 to just 4.1**, go straight to 5
and 7. The dashboard and docs are worth more than FR-7.

---

## Risk register (the four things that actually kill this)

| Risk | Early signal | Response |
|---|---|---|
| Actuator writes silently ignored | Setpoint logs change, zone temp doesn't | Wrong handle type. Check `Schedule:Compact` vs `Schedule:Constant` and the exact schedule name in the IDF. **Catch in Phase 0.3, not Phase 3.** |
| `pyenergyplus` won't import on Py3.13 | Phase 0.1 | Rebuild venv on 3.11. 15 min, not a debugging session. |
| Handles resolved too early → garbage/crash | Random `-1` handles or segfault | Guard on `api_data_fully_ready`, skip `warmup_flag`, cache after first success. |
| AI run shows no savings | Phase 3 exit check | Check `was_clamped` rate first; then widen unoccupied deadband in the prompt; then raise cadence. Do **not** tamper with the baseline. |
| Venue has no internet | Known unknown (`requirements.md` §9) | Ollama fallback must be **tested once in Phase 3**, not assumed. Pre-pull the model. Mocked carbon curve is already the default. |

---

## Skipped deliberately

- Docker (only if a judge-reproducibility ask appears — README + `requirements.txt` covers it).
- Any ORM, any web framework, any config system beyond `.env`.
- Layers 8/9/10 — future-work slide bullets only, per `requirements.md` §2.
