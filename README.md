# Eco-Loop Building Agents

A closed-loop supervisory controller for building HVAC, where an open-source LLM reads live
state out of a running EnergyPlus simulation over MCP, reasons about comfort and energy, and
writes thermostat setpoints back into the same simulation while it is still running.

Submitted for the Honeywell Physical AI hackathon.

**Documentation**

| | |
|---|---|
| **Usable guide** — install, CLI, config, troubleshooting | [`docs/guide/`](docs/guide/README.md) |
| Results and methodology | [`docs/guide/07-results.md`](docs/guide/07-results.md) |
| How the loop works | [`docs/guide/04-architecture.md`](docs/guide/04-architecture.md) |
| System specification and schema | [`spec.md`](spec.md) |
| Scope and tier decisions | [`docs/project/requirements.md`](docs/project/requirements.md) |
| Phase plan, hardening log, demo script | [`docs/project/`](docs/project/) |
| Everything, indexed | [`docs/`](docs/README.md) |

---

## Result

Seven simulated days, Chicago July, five-zone office. Baseline and AI run share the same IDF,
the same weather and the same schedules. The only difference is that the AI run writes
setpoints.

| | Baseline | AI | Change |
|---|---|---|---|
| Total building electricity | 920.23 kWh | 889.46 kWh | **-3.34%** |
| HVAC electricity | 233.85 kWh | 203.08 kWh | **-13.16%** |
| Peak demand | 18.333 kW | 17.423 kW | **-4.96%** |
| Comfort violations (occupied) | 0 | 2 | +0.01 degree-hours |

85 decisions, zero agent failures, no degradation, zero setpoint reversals, zero write-time
clamps. Model: `openai/gpt-oss-120b` via Groq, 2-hour supervisory cadence.

```powershell
python main.py metrics runs/ai_7day --against runs/baseline
```

Both traces are committed. The two comfort violations are a 0.02 C dip below the floor for two
timesteps: real, reported, and not rounded away. Against the best hand-written rule measured
beforehand (+3.24% / +12.74%), this is **competitive with a tuned rule rather than a decisive
win over one**, and [`docs/guide/07-results.md`](docs/guide/07-results.md) says so in full.

---

## Status

| Phase | Scope | State |
|---|---|---|
| 0 | Live EMS loop, one sensor to one hardcoded setpoint, multi-day run, timed | Done |
| 1 | Baseline mode, five-zone logging, metrics harness | Done |
| 2 | MCP server, FR-2 safety clamp, FR-3 SQLite audit trail | Done |
| 3 | LLM agent, provider layer, prompt, degradation path, 7-day AI run | Done |
| 5 | Savings dashboard (one self-contained HTML file, not Streamlit) | Done |
| 4 | Carbon and peak signals, fault watchdog, EnergyPlus self-correction | Not built |
| 6 | Multi-agent debate, pre-conditioning | Out of scope |
| 7 | Demo video, submission packaging | In progress |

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

The simulation is close to free, so the entire per-timestep budget is LLM latency. Calling the
model on every timestep would mean 672 calls and 672 opportunities to fail. A supervisory
cadence brings that to 85, with a deterministic controller applying the last decision on the
timesteps in between, which is also how real supervisory control works.

Measured model latency, net of deliberate rate-limit waiting: `gpt-oss-120b` about 1.4 s,
`llama-3.3-70b` about 1.0 s, `gemini-flash-latest` about 19.9 s.

**Cadence is set by token quota, not by preference.** A decision costs about 1770 tokens, so a
169-decision hourly run costs roughly 299K tokens. No free tier covers that with a capable
model, which is why the published run uses a 2-hour cadence. The arithmetic is in
[`docs/guide/03-configuration.md`](docs/guide/03-configuration.md#token-budget-and-cadence).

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
| Occupied cooling to 24.5 °C | +1.85% | +7.30% | 0 | 0.00 |
| 25.0 °C plus precool 04:00 to 06:00 | +3.26% | +12.82% | 0 | 0.00 |
| Scripted controller through MCP | +3.24% | +12.74% | 0 | 0.00 |
| Phase 0 bang-bang law | −0.35% | −1.39% | 0 | 0.00 |

About 3.3% facility and 12.8% HVAC is roughly the ceiling for pure setpoint control on this
model in this weather week.

The comfort column deserves comment, because it changed during Phase 2. Before the write-time
validator existed, the 25.0 °C policy produced six violations and the bang-bang law produced
thirty-one, since parking a setpoint at the band edge leaves no margin for overshoot. Once the
clamp began revalidating the setpoint pair on every timestep rather than only at decision time,
those violations went to zero for every policy tested, including the deliberately bad one.

That is worth stating plainly rather than claiming as a controller result. Comfort compliance
here is a property of the safety layer, not of whichever policy is driving. It also set the bar
the LLM had to clear: it could not justify itself on comfort, because a lookup table protected
by the same clamp already achieved zero violations. It had to earn its place on energy.

It did, narrowly: +3.34% against the best fixed rule's +3.24%, plus a peak reduction no fixed
rule achieved. It also incurred two marginal comfort violations that the fixed rules did not,
which is the first honest qualification on the result.

---

## Requirements traceability

| ID | Requirement | State | Where |
|---|---|---|---|
| FR-1 | Core supervisor loop, `get_state` then `set_setpoint` per timestep | **Built.** 85 LLM decisions over a full 7-day run, zero failures | `ecoloop/runner.py`, `ecoloop/agent.py`, `ecoloop/mcp_server.py` |
| FR-2 | Deterministic validator, clamp before any write, degrade safely on failure | **Built.** Two clamps (decision time and write time), hard timeout, safe default on failure, three-strikes degradation. 15 checks in `tests/test_degradation.py` | `ecoloop/safety.py`, `ecoloop/agent.py` |
| FR-3 | Audit trail with a required natural-language reason | Built | `ecoloop/db.py` |
| FR-4 | Carbon intensity and peak demand in the state payload | Not built | — |
| FR-5 | Fault watchdog, per-zone fallback, exclusion from the savings claim | Not built. Table created; `metrics.compare` already carries `zones_excluded_from_ai_claim` | — |
| FR-6 | EnergyPlus error parsing and narrow IDF self-correction | Not built. Table created | — |
| FR-7 | Multi-agent debate, rate-limited | Not built. Out of scope | — |
| FR-8 | Occupancy and weather pre-conditioning | Not built. Out of scope | — |

Baseline methodology from section 5 of the requirements is locked in and enforced by test rather
than by convention.

### Deliverables against the problem statement

| Deliverable | State |
|---|---|
| Unified Python codebase, E+ wrapper, agent orchestration, communication bus | **Done.** `ecoloop/`, five test suites, all green |
| Base IDF plus runtime-modified versions | **Partial.** `models/base.idf` ships. Eco-Loop actuates setpoints live rather than emitting modified IDFs, so "modified versions" is not satisfied as literally worded. Closing it needs FR-6 or an effective per-run IDF export. |
| Quantitative savings dashboard | **Done.** `runs/ai_7day/dashboard.html`, committed, opens from disk, no server |
| System architecture document | **Done.** [`docs/guide/04-architecture.md`](docs/guide/04-architecture.md) covers tool-calling architecture, prompt engineering, latency management and log handling; `docs/project/phase-record.md` holds the per-phase measured record |
| Demo video, maximum three minutes | **In progress.** Script and commands in [`docs/project/demo-script.md`](docs/project/demo-script.md); `main.py replay` renders the loop without needing provider quota |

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

Short version below. The full guide, including troubleshooting, is
[`docs/guide/01-getting-started.md`](docs/guide/01-getting-started.md).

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

### An LLM-driven run

Set a provider in `.env`. Any OpenAI-compatible endpoint works through `LLM_PROVIDER=openai`:

```ini
LLM_PROVIDER=openai
LLM_MODEL=llama-3.3-70b-versatile
LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_API_KEY=gsk_...
LLM_MIN_INTERVAL_S=9
```

```bash
python main.py run --mode ai --cadence 120 --out runs/ai_7day
python main.py metrics runs/ai_7day --against runs/baseline
python main.py dashboard runs/ai_7day --against runs/baseline
```

Budget about 20 minutes. **Choose the cadence from your provider's token quota, not by
preference.** A decision costs about 1770 tokens, so an hourly 7-day run needs roughly 299K,
which no free tier covers with a capable model. The table is in
[`docs/guide/03-configuration.md`](docs/guide/03-configuration.md#token-budget-and-cadence). Getting this
wrong causes the run to exhaust its quota partway and degrade to rule-based control.

### Seeing the loop without spending quota

```bash
python main.py replay 14 --baseline-run-id 7 --speed 2 --limit 6
python main.py actions 14 --limit 8
```

`replay` re-renders a finished run's decision loop from the audit trail: the payload the model
received, the tool calls it returned with their reasons, and each actuator write. No API calls.
`ECOLOOP_VERBOSE=1` prints the same detail during a live run.

### Smoke-testing the write path

```bash
.venv/Scripts/python main.py run --mode hardcoded --out runs/hardcoded
.venv/Scripts/python main.py metrics runs/hardcoded --against runs/baseline
```

The hardcoded mode is Phase 0 bang-bang control. It exists to prove actuator writes land, and it
deliberately performs worse than the baseline. A reading near −0.35% facility with zero comfort
violations means the control path is healthy and the safety layer is holding a bad policy inside
the band.

### Test suites

No test framework. Each file runs standalone and asserts.

```bash
.venv/Scripts/python tests/test_safety.py           # FR-2 clamp, no deps
.venv/Scripts/python tests/test_config_and_audit.py # config is single-sourced, no deps
.venv/Scripts/python tests/test_degradation.py      # 15 failure-path checks, no LLM needed
.venv/Scripts/python tests/test_runner.py           # sim clock, baseline, energy reconciliation
.venv/Scripts/python tests/test_mcp_roundtrip.py    # full 7-day run driven through MCP
```

None require an API key. The first three need neither EnergyPlus nor a network.

Expected output:

```
tools ok: ['get_state', 'set_setpoint'], reason is required
clamp through tool ok: 900 -> 25.0 (cooling 900.00 -> 25.00 (bounds 22.5-25.0))
tool guards ok: blank reason and unknown zone both rejected
audit row ok: warm afternoon, widen band
full MCP run ok: 169 decisions, 845 audit rows, 23.71s wall clock
  scripted controller: +3.24% facility / +12.74% HVAC, 0 violations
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
twice. Fuller versions are in [`docs/project/phase-record.md`](docs/project/phase-record.md).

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
  runner.py        EnergyPlus callbacks, handle resolution, control modes, write path
  agent.py         provider layer, prompt construction, degradation path
  mcp_server.py    FastMCP tools: get_state, set_setpoint
  mcp_client.py    synchronous MCP client usable from inside the callback
  safety.py        FR-2 validator, pure functions
  state.py         shared snapshot and pending setpoints, one RLock
  db.py            SQLite schema, migrations, inserts
  metrics.py       kWh, comfort, peak, baseline comparison
  config.py        every tunable, read once
  dashboard.py     self-contained HTML savings report
  replay.py        re-render a finished run's loop from the audit trail
tests/             five standalone suites, no framework
models/            base.idf, weather.epw
docs/
  guide/           how to use it: install, CLI, config, architecture, safety, troubleshooting
  project/         how it got here: problem statement, requirements, phase record, demo script
runs/              per-run output; ai_7day and baseline are committed as evidence
main.py            CLI entry point
ecoloop.db         audit trail
```

---

## What is left

**Demo video.** Script, narration and exact commands are in
[`docs/project/demo-script.md`](docs/project/demo-script.md). `main.py replay` re-renders a finished run's
decision loop from the audit trail, so the loop can be filmed without provider quota or an
18-minute wait.

**Deliverable 2, "modified versions generated during runtime evaluation."** Eco-Loop actuates
setpoints live rather than emitting modified IDFs, so this is not satisfied as literally
worded. Two ways to close it: build FR-6, where the model reads extracted EnergyPlus error text
and proposes a field-level IDF fix, or export the effective per-run IDF, which is far cheaper
and arguably satisfies the wording.

**FR-4, carbon and peak signals.** Carbon intensity and a peak-demand threshold enter the
`get_state` payload, with a mocked day and night curve as the default so a demo never depends
on venue internet. Without this, load shifting is judged on energy alone.

**FR-5, sensor watchdog.** Track a rolling window per zone, flag a zone whose temperature does
not respond to a setpoint move, drop it to rule-based control, and exclude it from the savings
claim. `metrics.compare` already carries `zones_excluded_from_ai_claim` for exactly this, and
the `anomalies` table and `watchdog_fallback` action source are reserved.

**The experiment that would actually justify the approach.** One week of Chicago July does not
show that a language model generalises better than a tuned rule, because on that week it barely
beats one. Multiple climates and seasons, with the same fixed rule as the control, is the
experiment that would.

---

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

The margin over a tuned fixed rule is thin: 0.10 percentage points at the meter, 0.42 on HVAC,
plus a peak reduction the fixed rule did not achieve. One week of one climate does not
demonstrate the thing that would justify a language model over a rule, which is generalising to
conditions nobody wrote a rule for. Multiple climates and seasons is the obvious next
experiment.

Hourly supervisory cadence is not reachable on a free provider tier with a capable model. The
published run uses a 2-hour cadence for quota reasons, not control reasons.

FR-4 (carbon and peak signals), FR-5 (sensor watchdog) and FR-6 (EnergyPlus self-correction)
are not built. The `anomalies` and `eplus_errors` tables and the `watchdog_fallback` action
source are reserved for them.
