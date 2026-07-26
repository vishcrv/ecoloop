# Eco-Loop Building Agents

A closed-loop supervisory controller for building HVAC, where an open-source LLM reads live
state out of a running EnergyPlus simulation over MCP, reasons about comfort and energy, and
writes thermostat setpoints back into the same simulation while it is still running.

Submitted for the Honeywell Physical AI hackathon. The work is staged in phases, and this
document describes what exists today, what has been measured, and what is left to build.

- Scope and tier decisions: [`docs/requirements.md`](docs/requirements.md)
- System shape and schema: [`spec.md`](spec.md)
- Phase plan with exit criteria: [`docs/implementation-plan.md`](docs/implementation-plan.md)
- Measured results and design rationale: [`docs/architecture.md`](docs/architecture.md)

---

## Status

Phases 0 through 2 are built, tested, and committed. The simulation bridge, the baseline
methodology, the MCP tool surface, the safety validator, and the audit trail all work end to
end across a full seven-day run. The loop has been driven through MCP by a scripted controller
with no LLM attached, which was deliberate: debugging protocol plumbing and model
nondeterminism at the same time is expensive.

| Phase | Scope | State |
|---|---|---|
| 0 | Live EMS loop, one sensor to one hardcoded setpoint, multi-day run, timed | Done |
| 1 | Baseline mode, five-zone logging, metrics harness | Done |
| 2 | MCP server, FR-2 safety clamp, FR-3 SQLite audit trail | Done |
| 3 | LLM agent, prompt, degradation path, first AI run | Next |
| 4 | Carbon and peak signals, fault watchdog, EnergyPlus self-correction | Planned |
| 5 | Streamlit savings dashboard | Planned |
| 6 | Multi-agent debate, pre-conditioning (conditional on latency) | Conditional |
| 7 | Architecture document, demo video, slide deck, submission packaging | Planned |

The Phase 3 commit will be the first state that is submittable on its own. Everything after
that improves the score rather than enabling it.

---

## What the system does

EnergyPlus runs a five-zone office model against a Chicago TMY3 weather file. At the end of
every fifteen-minute zone timestep it calls into Python synchronously, which means the
simulation clock stops while the callback runs. The callback reads zone temperatures,
occupancy, thermostat setpoints, outdoor conditions, and three electricity meters, then
publishes that snapshot to a shared state object.

Once per simulated hour the agent is invoked. It calls `get_state` over MCP, decides, and calls
`set_setpoint` for each zone with a one-line justification. The tool validates the proposal and
parks it in shared state. The EnergyPlus callback picks it up and performs the actuator write
on its own thread. Between decisions, the last set of setpoints stays in force and is
revalidated on every timestep.

```mermaid
flowchart LR
    SIM["EnergyPlus<br/>simulation engine"]

    subgraph proc["single OS process"]
        direction TB

        subgraph ep["main thread"]
            CB["zone timestep callback"]
            ACT["write-time revalidation<br/>then actuator write"]
        end

        ST[("shared state<br/>snapshot + pending<br/>setpoints, one RLock")]

        subgraph srv["MCP server, daemon thread"]
            T1["get_state"]
            T2["set_setpoint"]
            CLAMP["FR-2 validator"]
        end

        subgraph cli["agent, asyncio loop thread"]
            AG["LLM + MCP client"]
        end

        DB[("SQLite<br/>audit trail")]
    end

    SIM -->|"synchronous callback"| CB
    CB -->|"publish, lock held briefly"| ST
    CB -->|"invoke on cadence, no lock held"| AG
    AG -->|"tool call"| T1
    AG -->|"tool call"| T2
    T1 -->|"read"| ST
    T2 --> CLAMP
    CLAMP -->|"stage"| ST
    CLAMP -->|"log action and reason"| DB
    ST -->|"read pending"| ACT
    ACT -->|"set_actuator_value"| SIM
```

Two rules hold the design together.

The tool stages and the callback writes. `set_setpoint` never touches the EnergyPlus API. It
validates, records, and parks a value; the callback actuates. Every EnergyPlus API call
therefore happens on the one thread EnergyPlus owns, which removes a whole class of crash from
a criterion worth 30% of the score.

The lock is never held across an agent call. The callback publishes state under the lock,
releases it, invokes the agent, then re-acquires briefly to read what was staged. Holding it
across the call would deadlock the agent's own tool invocations against the callback that
triggered them.

### One decision cycle

```mermaid
sequenceDiagram
    participant EP as EnergyPlus
    participant CB as ControlLoop
    participant S as shared state
    participant A as agent
    participant M as MCP server
    participant DB as SQLite

    EP->>CB: end of zone timestep
    CB->>CB: skip if warmup or data not ready
    CB->>EP: read temps, occupancy, meters
    CB->>S: publish snapshot
    alt supervisory cadence due (hourly)
        CB->>A: decide(snapshot)
        A->>M: get_state()
        M->>S: read
        M-->>A: zones, bounds, comfort band
        A->>M: set_setpoint(zone, cooling, reason)
        M->>M: clamp against live setpoints
        M->>S: stage result
        M->>DB: insert action row, reason NOT NULL
        M-->>A: final value + whether it was clamped
    end
    CB->>S: read pending setpoints
    CB->>CB: revalidate pair at write time
    CB->>EP: set_actuator_value
```

---

## Measured results

Everything below comes from runs on this machine and is reproducible with the commands in the
next section. Nothing here is projected.

### Timing, which set the architecture

| Measurement | Value |
|---|---|
| Median callback round-trip | 0.0016 ms |
| Wall clock, seven simulated days | 0.83 s |
| Controllable timesteps per run | 672 |
| MCP overhead per tool call | about 30 ms |
| 845 MCP calls across a full run | 25.2 s |

The simulation is close to free, so the entire per-timestep budget is LLM latency. At an
assumed 1.5 s round trip, calling the model on every timestep would add roughly seventeen
minutes of wall clock and 672 opportunities to fail. Hourly cadence brings that to 169 calls
and about four minutes, which is why `LLM_CADENCE_MINUTES` defaults to 60. A deterministic
controller applies the last decision on the timesteps in between, which is also how real
supervisory control works.

### Baseline

The baseline and AI runs share one code path, one IDF, one weather file, and one occupancy
schedule. The only difference is that baseline mode returns no setpoints, so EnergyPlus native
schedules run the building. A test asserts that baseline mode proposes nothing even when handed
a 30 °C occupied zone.

| Metric | Baseline |
|---|---|
| Facility electricity | 920.23 kWh |
| HVAC and plant electricity | 233.85 kWh, 25.4% of facility |
| Peak demand | 18.33 kW |
| Occupied zone-timesteps | 1100 |
| Occupied temperature range | 22.2 to 23.9 °C |
| Comfort violations | 0 |

### Why two energy numbers are reported

Lights account for 1.56 GJ and plug loads for 0.91 GJ. Both are schedule-driven, identical in
both runs, and together they make up about three quarters of the electricity bill. Only HVAC and
plant respond to setpoint control at all, so a facility-level percentage understates the
controller's effect by roughly four times.

The reporting shows both figures together. Facility percentage is what the problem statement
asks for and stays the headline. HVAC percentage is what the controller actually moved. Quoting
either one alone would misrepresent the result.

### Achievable headroom

Fixed policies were run before any LLM work started, to find out whether a positive result was
even available on this model. All figures below are from the current build.

| Strategy | Facility | HVAC | Violations | Degree-hours |
|---|---|---|---|---|
| Occupied cooling to 25.0 °C | +3.24% | +12.74% | 0 | 0.00 |
| Occupied cooling to 24.5 °C | +1.85% | +7.28% | 0 | 0.00 |
| 25.0 °C plus precool 04:00 to 06:00 | +3.29% | +12.93% | 0 | 0.00 |
| Scripted controller through MCP | +3.24% | +12.76% | 0 | 0.00 |
| Phase 0 bang-bang law | −0.17% | −0.66% | 0 | 0.00 |

About 3.3% facility and 12.9% HVAC is roughly the ceiling for pure setpoint control on this
model in this weather week.

The comfort column deserves comment, because it changed during Phase 2. Before the write-time
validator existed, the 25.0 °C policy produced six violations and the bang-bang law produced
thirty-one, since parking a setpoint at the band edge leaves no margin for overshoot. Once the
clamp began revalidating the setpoint pair on every timestep rather than only at decision time,
those violations went to zero for every policy tested, including the deliberately bad one.

That is worth stating plainly rather than claiming as a controller result. Comfort compliance
here is a property of the safety layer, not of whichever policy is driving. It also raises the
bar for Phase 3: the LLM cannot justify itself on comfort, because a lookup table protected by
the same clamp already achieves zero violations. It has to earn its place on energy, and on
reacting to inputs a fixed schedule has no access to, which is what the Phase 4 carbon, peak
demand, and fault signals are for.

---

## Requirements traceability

| ID | Requirement | State | Where |
|---|---|---|---|
| FR-1 | Core supervisor loop, `get_state` then `set_setpoint` per timestep | Partial. Loop, tools, and cadence built; LLM not yet attached | `ecoloop/runner.py`, `ecoloop/mcp_server.py` |
| FR-2 | Deterministic validator, clamp before any write, degrade safely on failure | Built. `safe_default()` exists; timeout and consecutive-failure handling lands in Phase 3 | `ecoloop/safety.py` |
| FR-3 | Audit trail with a required natural-language reason | Built | `ecoloop/db.py` |
| FR-4 | Carbon intensity and peak demand in the state payload | Not built | Phase 4 |
| FR-5 | Fault watchdog, per-zone fallback, exclusion from the savings claim | Table created, logic not built. `metrics.compare` already carries `zones_excluded_from_ai_claim` | Phase 4 |
| FR-6 | EnergyPlus error parsing and narrow IDF self-correction | Table created, tool not built | Phase 4 |
| FR-7 | Multi-agent debate, rate-limited | Not built, gated on measured LLM latency | Phase 6 |
| FR-8 | Occupancy and weather pre-conditioning | Not built | Phase 6 |

Baseline methodology from section 5 of the requirements is locked in and enforced by test rather
than by convention.

### Deliverables against the problem statement

| Deliverable | State |
|---|---|
| Unified Python codebase, E+ wrapper, agent orchestration, communication bus | Built through Phase 2; agent orchestration lands in Phase 3 |
| Base IDF plus runtime-modified versions | Base IDF in `models/base.idf`. Runtime-modified variants are produced by FR-6 in Phase 4 |
| Quantitative savings dashboard | Metrics layer done and verified. Streamlit front end is Phase 5 |
| System architecture document | `docs/architecture.md`, written per phase as results land |
| Demo video, maximum three minutes | Phase 7, scripted in the implementation plan |

---

## Data model

```mermaid
erDiagram
    runs ||--o{ actions : "produces"
    runs ||--o{ timeseries : "records"
    runs ||--o{ anomalies : "flags"
    runs ||--o{ eplus_errors : "captures"

    runs {
        int run_id PK
        text run_type "baseline or ai or hardcoded"
        text idf_file
        text weather_file
        text started_at
        text ended_at
    }
    actions {
        int id PK
        int run_id FK
        text timestamp "sim clock"
        text zone
        real proposed_cooling
        real final_cooling
        int was_clamped
        text clamp_note
        text reason "NOT NULL"
        text action_source
    }
    timeseries {
        int id PK
        int run_id FK
        text sim_time
        text zone
        real zone_temp_c
        real occupants
        real facility_electricity_j
        real hvac_electricity_j
    }
    anomalies {
        int id PK
        int run_id FK
        text zone
        text description
        int fallback_triggered
    }
    eplus_errors {
        int id PK
        int run_id FK
        text severity
        text error_text
        text proposed_fix
        int applied
    }
```

`actions.reason` is `NOT NULL`, and `log_action` raises on a blank string. An action the model
cannot justify in one line does not get written at all, so explainability is enforced by the
schema instead of by hoping the prompt is obeyed.

---

## Running it

### Prerequisites

EnergyPlus 26.1.0 or later, which ships `pyenergyplus` inside the install directory. It is not
a PyPI package. The portable zip from the NREL release page works without an installer or admin
rights. Python 3.11 or later; this was developed on 3.13.7. The EnergyPlus API is ctypes over a
DLL, so the interpreter bundled with EnergyPlus does not have to match yours.

### Setup

```bash
git clone <repo-url> && cd honeywell
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt

cp .env.example .env
# then edit EPLUS_INSTALL_PATH to point at the directory containing pyenergyplus/
```

The model and weather file are already in `models/`. `base.idf` is `5ZoneAirCooled.idf` from the
EnergyPlus examples, modified in three ways: the run period is July 1 to 7 instead of a full
year, `Output:Meter,Electricity:Facility` is added at timestep resolution, and four zone
variables are reported per timestep.

### Baseline run and metrics

```bash
.venv/Scripts/python main.py run --mode baseline --out runs/baseline
.venv/Scripts/python main.py metrics runs/baseline
```

The run takes under a second and writes `runs/baseline/trace.csv`, a run report, the full
EnergyPlus output set, and 3360 rows into `ecoloop.db`.

### Smoke-testing the write path

```bash
.venv/Scripts/python main.py run --mode hardcoded --out runs/hardcoded
.venv/Scripts/python main.py metrics runs/hardcoded --against runs/baseline
```

The hardcoded mode is Phase 0 bang-bang control. It exists to prove actuator writes land, and it
deliberately performs worse than the baseline. A reading near −0.17% facility with zero comfort
violations means the control path is healthy and the safety layer is holding a bad policy inside
the band.

### Test suites

No test framework. Each file runs standalone and asserts.

```bash
.venv/Scripts/python tests/test_safety.py        # FR-2 clamp, no EnergyPlus needed
.venv/Scripts/python tests/test_runner.py        # sim clock, baseline, energy reconciliation
.venv/Scripts/python tests/test_mcp_roundtrip.py # full 7-day run driven through MCP
```

Expected output:

```
tools ok: ['get_state', 'set_setpoint'], reason is required
clamp through tool ok: 900 -> 25.0 (cooling 900.00 -> 25.00 (bounds 22.5-25.0))
tool guards ok: blank reason and unknown zone both rejected
audit row ok: warm afternoon, widen band
full MCP run ok: 169 decisions, 845 audit rows, 23.71s wall clock
  scripted controller: +3.24% facility / +12.76% HVAC, 0 violations
all MCP checks passed
```

`test_runner.py` depends on `runs/baseline` existing, so run the baseline first. The MCP test
writes to a temporary database and deletes it afterwards, so it never touches `ecoloop.db`.

### Running the MCP server on its own

```bash
.venv/Scripts/python -m ecoloop.mcp_server
```

Serves streamable HTTP on `127.0.0.1:8000/mcp` and can be pointed at with any MCP client, which
is useful for the demo. Inside a simulation run the same server is started on port 8765 in a
daemon thread by `mcp_server.serve()`.

### What each test guards

`test_safety.py` covers the clamp with the malformed input a language model actually produces:
`None`, `"twenty"`, `NaN`, `±inf`, ±1e9, inverted setpoint pairs, and a 169-pair property check
confirming that no input combination yields an out-of-envelope output.

`test_runner.py` checks the simulated clock, asserts that baseline mode never actuates, confirms
that the facility energy figure is not multiplied by the zone count, and reconciles the summed
meters against the EnergyPlus End Uses report. That last check currently agrees to 0.09%, and it
matters because that figure is the denominator of every savings claim.

`test_mcp_roundtrip.py` drives 672 EnergyPlus timesteps entirely through MCP tool calls and
verifies 169 decisions, 845 audit rows, 3360 timeseries rows, and a clean exit code.

---

## Safety design

The clamp is the hard guarantee behind the comfort score, so it is a pure module with no
EnergyPlus, no database, and no network. That makes it exhaustively testable and means it still
works when the model has timed out or returned prose instead of JSON.

```mermaid
flowchart TD
    P["proposal from LLM"] --> C1{"finite number?"}
    C1 -->|no| DROP["ignore that side,<br/>note it in the audit row"]
    C1 -->|yes| C2["clamp to envelope<br/>cooling 22.5-25.0<br/>heating 20.0-23.0"]
    C2 --> C3{"deadband >= 1.5 K<br/>against LIVE setpoints?"}
    C3 -->|no| FIX["move the unproposed side,<br/>or raise cooling if heating is at floor"]
    C3 -->|yes| OK["stage"]
    FIX --> OK
    DROP --> OK
    OK --> W["revalidated again at write time,<br/>every timestep"]
    W --> EP["EnergyPlus actuator"]
    FAIL["agent timeout or exception"] --> SD["safe_default: 23.9 / 22.2,<br/>the baseline schedule values"]
    SD --> W
```

The clamp promises that the setpoint commanded to EnergyPlus always sits inside the safe
envelope. It does not promise that zone temperature never leaves the comfort band, because
physics overshoots and equipment can be capacity-limited on a hot afternoon. That residual is
measured as degree-hours in `metrics.py` rather than hidden.

The cooling floor is 22.5 °C rather than 22.0 for a specific reason. Enforcing the deadband can
push heating down to `cooling − 1.5`, and 22.5 − 1.5 = 21.0 is exactly the comfort floor. A
lower cooling bound would let the guard push heating below the band it exists to protect.

---

## Engineering notes

These are the problems that cost real time, recorded so the next person does not pay for them
twice. Fuller versions are in [`docs/architecture.md`](docs/architecture.md).

### A one-sided setpoint proposal terminated the simulation

The scripted controller precooled to 22.0 °C at 05:00. At 06:00 the occupied schedule raised the
heating setpoint to 22.2 °C underneath it, heating now exceeded cooling, and EnergyPlus stopped:

```
** Severe ** DualSetPointWithDeadBand: Effective heating set-point higher than
             effective cooling set-point
**  Fatal ** Program terminates due to above conditions.
```

Validating the proposal in isolation cannot catch this, because at 05:00 the pair was still
valid. The fix has two parts. The clamp takes the zone's current setpoints as context and will
move the side that was not proposed. More importantly it re-runs at write time on all 672
timesteps rather than only on the 169 decision ticks, since that is the only point where the
effective pair is known. A decision-time-only clamp would have shipped a controller that dies
on day one.

### Electricity:Facility does not resolve in EnergyPlus 26.1.0

117 of 118 available meters resolve by name. Only `Electricity:Facility` returns −1. Meter
handles are zero-based indices into the available-meter list, and that meter sits at index 0,
so its handle collides with the API's not-found sentinel. The workaround sums its three
constituents, which `eplusout.mtd` confirms are exhaustive for this model:

```
Electricity:Facility == Electricity:Building + Electricity:HVAC + Electricity:Plant
```

### Meters accumulate over the zone timestep, variables do not

The first workaround read the `Facility Total Purchased Electricity Energy` variable instead.
It undercounted total electricity by about 55%, because that variable reports per HVAC system
sub-timestep and the callback only ever observes the last sub-step. Meters accumulate to the
zone timestep and are the correct read. Verified against the EnergyPlus End Uses report at
0.09% agreement.

The same defect explains why `exchange.minutes()` returns values such as 65 and 68. It tracks
the system sub-timestep, so the simulated clock is derived from `zone_time_step_number()`.

### The last timestep of a day is hour 24 with yesterday's date

Formatting `hour % 24` by hand labelled midnight of the next day as 00:00 of the day that had
just ended. Rows sorted wrongly, and the hourly cadence fired an extra decision at every day
boundary, producing 175 decisions instead of 169. Building the timestamp from a real `datetime`
and letting `timedelta` carry the rollover fixes the label and the cadence together.

### Zones share one thermostat schedule

All five zones reference the same `Clg-SetP-Sch`, so the `Schedule:Compact` actuator moves the
whole building at once. Per-zone control uses the `Zone Temperature Control` actuator, which is
keyed by zone name. Phase 0 probed both routes and reported which one it took, so this was known
before Phase 2 needed it rather than discovered during it.

---

## Repository layout

```
ecoloop/
  runner.py        EnergyPlus process, callbacks, control modes, cadence
  state.py         shared snapshot and pending setpoints, one RLock
  safety.py        FR-2 validator, pure functions
  db.py            SQLite schema and inserts
  mcp_server.py    FastMCP tools: get_state, set_setpoint
  mcp_client.py    synchronous MCP client usable from inside the callback
  metrics.py       kWh, comfort, peak, baseline comparison
tests/             three standalone suites, no framework
models/            base.idf, weather.epw
runs/              per-run EnergyPlus output, gitignored
docs/              requirements, plan, architecture
main.py            CLI entry point
ecoloop.db         audit trail
```

---

## Proposed submission

The remaining work is scoped so that the submission is complete even if the optional tiers are
cut. Documentation and the video are treated as budgeted work rather than leftover time, because
they carry 10% of the score directly and gate how the other 90% is perceived.

Phase 3 attaches the LLM. A provider abstraction of two functions covers Groq or Together
through the OpenAI-compatible SDK and Ollama through its own endpoint. Tool schemas come from
the MCP server's own `list_tools()` rather than being written a second time. The system prompt
states the comfort band and setpoint envelope as instructions, tells the model that a clamp
means it proposed badly, and requires a one-line reason on every call. Failure handling wraps
the call once: a hard timeout, then fall back to the last valid setpoint, tag the action as a
fallback, and continue. After three consecutive failures the run degrades to rule-based control
for the remainder and says so in the log. A completed degraded run scores better than a crashed
clever one.

Phase 4 closes the two gaps the requirements flagged. Carbon intensity and a peak demand
threshold enter the `get_state` payload, with a mocked day and night curve as the default so the
demo never depends on venue internet. The watchdog tracks a rolling two-hour window per zone and
flags a zone whose temperature does not respond to a setpoint move, then drops that zone to
rule-based control and excludes it from the savings claim. `metrics.compare` already carries the
exclusion field for exactly this. The self-correction tool parses the `.err` file, returns only
the last twenty severe entries, and lets the model propose a field-level fix that a Python
applier will accept only if it changes a value on an existing object. A deliberately broken IDF
is kept in the repository so the broken to fixed to running cycle can be demonstrated in about
twenty-five seconds of video.

Phase 5 is the dashboard. One Streamlit page reading `ecoloop.db`, with the percentage reduction
as the headline, facility power overlaid for both runs, zone temperature against a shaded comfort
band, and the audit table with a wide reason column. That table is the explainability
deliverable, and it is also the most convincing thing a judge can be shown.

Phase 6 is conditional and gated on the measured single-call latency from Phase 3. If one call
exceeds about three seconds, the multi-agent debate is dropped rather than half-built, and the
architecture document states why. A reasoned omission reads better than a feature that stalls
during a demo.

Phase 7 packages everything. The architecture document already covers the four topics the
problem statement names, and grows a future-work section covering reflective memory, LLM
lookahead, and multi-instance coordination, which were scoped out on purpose rather than
attempted and abandoned.

### Known limitations

CO2 and PMV are absent from the state payload. CO2 needs a `ZoneAirContaminantBalance` object
and a generation schedule; PMV needs `Thermal Comfort Model 1 Type = Fanger` on all five
`People` objects. Neither exists in the stock IDF. Comfort is currently scored by temperature
band and degree-hours, which the baseline satisfies with zero violations, so the yardstick is
sound even without them.

The savings ceiling on this model is modest in facility terms, around 3.4%, because lighting and
plug loads dominate and no controller can touch them. This is a property of the building model
rather than of the approach, and reporting the HVAC figure alongside it is the honest way to
present it.

Results are from one weather week in July. A shoulder-season week would exercise heating and
cooling together and would be the first thing to add with spare time.
