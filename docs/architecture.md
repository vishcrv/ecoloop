# Eco-Loop — System Architecture

> Living document. Phase 0 is measured and real; later sections land as their phases do.
> See `docs/implementation-plan.md` for the phase plan.

---

## Phase 0 results (measured, 2026-07-26)

### Environment

| Item | Value |
|---|---|
| EnergyPlus | 26.1.0 (`6f2e40d102`), portable zip extract — no installer, no admin |
| Python | 3.13.7, local venv. `pyenergyplus` is ctypes-over-DLL, so the bundled-interpreter version is irrelevant to the external API |
| Building | `5ZoneAirCooled.idf` (5 conditioned zones + plenum, VAV, central chiller + boiler) |
| Weather | `USA_IL_Chicago-OHare.Intl.AP.725300_TMY3.epw` |
| Run period | July 1–7 (7 days), 15-minute zone timestep → **672 controllable timesteps** |
| Baseline thermostat | occupied weekdays 06:00–20:00 heat 22.2 / cool 23.9 °C; otherwise 16.7 / 29.4 °C |

### Latency budget (the number Phase 0 existed to produce)

| Measurement | Value |
|---|---|
| Median callback round-trip | **0.0016 ms** |
| Max callback round-trip | 0.371 ms |
| Total time inside callbacks, whole run | 0.033 s |
| Wall clock, full 7 simulated days | **0.83 s** |
| Callbacks fired / logged timesteps | 3942 / 672 (warmup + sizing correctly skipped) |
| Errors | 0 |

**The simulation is effectively free.** A 7-day run costs under a second, and the EMS bridge
itself is microseconds. That means the per-timestep budget is *entirely* LLM round-trip — there
is no simulation overhead to trade against.

Cadence arithmetic, at an assumed ~1.5 s hosted-LLM round trip:

| Cadence | LLM calls / run | Added wall clock |
|---|---|---|
| Every timestep (15 min) | 672 | ~17 min |
| **Every sim-hour (chosen)** | **168** | **~4.2 min** |
| Every 2 sim-hours | 84 | ~2.1 min |

**Decision: `LLM_CADENCE_MINUTES=60`.** A deterministic controller applies the last decision on
every one of the 672 timesteps; the LLM re-decides hourly. This keeps a full run demo-able in
minutes rather than a coffee break, cuts token spend 4×, and matches how supervisory control
actually works — the LLM sets strategy, the loop executes it.

**Tier-3 gate:** FR-7 (multi-agent debate, 3 sequential calls) stays viable as long as a single
call measures under ~3 s. To be re-checked with the real provider in Phase 3; if it exceeds
that, FR-7 is dropped rather than half-built.

### Control path

```
EnergyPlus (main thread)
  └─ callback_end_zone_timestep_after_zone_reporting   ← synchronous; sim clock is stopped here
       ├─ guard: api_data_fully_ready() and not warmup_flag()
       ├─ resolve handles ONCE, cache them
       ├─ read   sensors + meters
       ├─ decide (Phase 0: hardcoded; Phase 3+: last LLM decision, refreshed hourly)
       └─ write  actuator
```

Nothing is allowed to raise out of the callback — an exception there terminates the run, so the
whole body is wrapped and errors are counted, not propagated. This is the same guarantee FR-2's
degradation path will rely on in Phase 3.

### Three things Phase 0 found that would have cost hours later

**1. Per-zone actuation needs the right actuator, not the schedule.**
All five zones share one `Clg-SetP-Sch` schedule, so the `Schedule:Compact` actuator moves the
whole building at once. The `Zone Temperature Control` / `Cooling Setpoint` actuator is keyed by
zone name and resolves cleanly (handles 413/414 for SPACE1-1). Phase 0 probes both and reports
which route it took, so Phase 2's per-zone control is already known to work.

**2. `Electricity:Facility` does not resolve in EnergyPlus 26.1.0.**
117 of 118 available meters resolve; only `Electricity:Facility` returns −1. Meter handles are
0-based indices into the available-meter list, and `Electricity:Facility` is index 0 — its
handle collides with the API's not-found sentinel. Worked around by summing its three
constituents, which `eplusout.mtd` confirms are exhaustive for this model:

```
Electricity:Facility == Electricity:Building + Electricity:HVAC + Electricity:Plant
```

**3. Meters accumulate over the zone timestep; variables do not.**
The first workaround — reading the `Facility Total Purchased Electricity Energy` *variable* —
undercounted total electricity by ~55%, because that variable reports per HVAC *system*
sub-timestep and the callback only ever sees the last sub-step. Meters are accumulated to the
zone timestep and are the correct read. The same defect explains why `exchange.minutes()`
returns values like `09:65`: it tracks the system sub-timestep, so the sim-clock label is
derived from `zone_time_step_number()` instead.

Verified: summed meters vs EnergyPlus's own End Uses table — **3.3157 GJ vs 3.3200 GJ (0.13%)**,
the residual being the report's 2-decimal rounding. This reconciliation is asserted in
`tests/test_runner.py`, because it is the denominator of every savings claim that follows.

### Phase 0 exit criteria

| Check | Result |
|---|---|
| E+ completes standalone, 0 warnings / 0 severe | pass |
| 7-day run period, 672 timesteps, non-zero electricity | pass |
| Live loop writes setpoints, zone temperature responds (24.49 → 23.21 °C after a 23 °C write) | pass |
| Full run, 0 callback errors, exit code 0 | pass |
| Energy trace reconciles with E+ report | pass (0.13%) |
| Latency measured, cadence chosen | pass (60 min) |

---

## Phase 1 results — baseline + metrics (measured, 2026-07-26)

### Baseline methodology

Baseline and AI runs are the **same code path, same IDF, same weather, same occupancy
schedules**. The only difference is one line in `ControlLoop._control`: in `baseline` mode it
returns no setpoints, so EnergyPlus's native schedules run the building. Nothing else in the
loop changes — the same sensors are read and the same rows are logged, which is what makes the
comparison an apples-to-apples one rather than two differently-instrumented runs.

`tests/test_runner.py` asserts that baseline mode never proposes a write, even when handed a
30 °C occupied zone.

### Baseline run (July 1–7, Chicago TMY3)

| Metric | Value |
|---|---|
| Total facility electricity | **920.23 kWh** |
| HVAC + plant electricity | **233.85 kWh (25.4% of facility)** |
| Peak demand | 18.33 kW |
| Occupied zone-timesteps | 1100 |
| Occupied temperature range | 22.2 – 23.9 °C |
| Comfort violations | 0 |

### Comfort band: [21.0, 25.0] °C during occupied hours

Set from the baseline's own occupied temperature distribution, not guessed. The baseline tracks
its thermostat exactly (22.2–23.9 °C), so the band leaves ~1.1 °C of margin either side. Two
properties matter: the baseline passes it with zero violations — so any AI violation is caused,
not inherited — and there is real headroom for the controller to trade against. This is
asserted in the test suite; if the band ever stops being baseline-clean, the yardstick is wrong.

Comfort is scored two ways: violation *count* (how often) and **degree-hours outside the band**
(how badly). A controller that grazes the limit for one timestep should not score the same as
one that sits 2 °C outside it for an afternoon.

### The dilution problem, and why two energy numbers are reported

Lights (1.56 GJ) and plug loads (0.91 GJ) are schedule-driven, identical in both runs, and make
up ~75% of facility electricity. Only HVAC + plant (fan, chiller, boiler ancillary, pumps) can
respond to setpoint control at all. A facility-level percentage therefore understates the
controller's effect by roughly 4×.

Both numbers are reported, always together: **facility %** is what the problem statement asks
for and is the headline; **HVAC %** is what the controller actually moved. Claiming the HVAC
figure alone would be misleading, and claiming only the facility figure hides the real effect.

### Achievable headroom (measured, fixed-rule probe)

Before building the LLM, three fixed policies were run to establish the ceiling:

Measured **before** Phase 2's write-time validator existed:

| Strategy | Facility | HVAC | Violations | Degree-hours |
|---|---|---|---|---|
| Occupied cooling → 25.0 °C | +3.45% | +13.57% | 6 | 0.45 |
| Occupied cooling → 24.5 °C | +2.10% | +8.25% | 6 | 0.45 |
| → 25.0 °C + precool 04:00–06:00 | +3.35% | +13.20% | 3 | 0.17 |
| Phase-0 bang-bang (`--mode hardcoded`) | −0.14% | −0.56% | 31 | 1.37 |

Re-measured on the **current** build, after the clamp began revalidating the setpoint pair on
every timestep rather than only at decision time:

| Strategy | Facility | HVAC | Violations | Degree-hours |
|---|---|---|---|---|
| Occupied cooling → 25.0 °C | +3.24% | +12.74% | 0 | 0.00 |
| Occupied cooling → 24.5 °C | +1.85% | +7.30% | 0 | 0.00 |
| → 25.0 °C + precool 04:00–06:00 | +3.26% | +12.82% | 0 | 0.00 |
| Phase-0 bang-bang (`--mode hardcoded`) | −0.35% | −1.39% | 0 | 0.00 |

Two things follow, and the second one is uncomfortable.

~3.3% facility / ~12.8% HVAC is the ceiling for pure setpoint control on this model and weather
week. Energy savings barely moved between the two builds.

Comfort compliance did move, from 6 violations to 0 across every policy including the
deliberately bad one. That is the **safety layer's** result, not the controller's. It would be
easy to present zero violations as evidence of intelligent control; it is not. Any policy behind
this clamp gets the same number.

That changes the Phase 3 argument. The LLM cannot justify itself on comfort, because a lookup
table protected by the same validator already scores perfectly. It has to earn its place on
energy, and on responding to inputs a fixed schedule cannot see — carbon intensity, peak demand,
and stuck actuators, which is exactly what FR-4 and FR-5 supply in Phase 4. If the LLM lands at
~3.3% with no signal advantage, the honest conclusion is that this building's setpoint headroom
is schedule-shaped and the interesting work is elsewhere.

## Phase 2 results — MCP tool surface, safety clamp, audit trail (2026-07-26)

### Tool-calling architecture

```
                          ┌──────────────────────────── one OS process ─────────┐
                          │                                                     │
  EnergyPlus (main thread)│   MCP server (daemon thread)   MCP client (loop thr)│
        │                 │            │                          │             │
        │ callback        │            │  get_state ──────────────┤             │
        ├─ read sensors ──┼──► state ◄─┤                          │             │
        │                 │  singleton │  set_setpoint            │             │
        │ (no lock held)  │      ▲     │      ├─ FR-2 clamp       │             │
        ├─ invoke agent ──┼──────┼─────┼──────┤                   │             │
        │                 │      │     │      ├─ stage setpoint ──┘             │
        │                 │      └─────┼──────┤                                 │
        │                 │            │      └─ write audit row ──► SQLite     │
        ├─ read pending ──┼──► state   │                                        │
        └─ WRITE actuator │            │                                        │
                          └─────────────────────────────────────────────────────┘
```

Two design rules carry the whole thing:

**The tool stages; the callback writes.** `set_setpoint` never touches the EnergyPlus API. It
validates, records, and parks the value in the shared state; the E+ callback picks it up and
actuates on its next timestep. Every EnergyPlus API call therefore happens on exactly one
thread — the one EnergyPlus itself owns — which removes an entire class of crash from a
requirement scored 30% on not crashing.

**The lock is never held across an agent call.** The callback publishes state under the lock,
releases it, invokes the agent (which calls back in through MCP and takes the lock itself), then
re-acquires briefly to read what was staged. Holding it across the call would deadlock the
agent's own tool invocations.

MCP is the real SDK (`mcp` 1.28.1, FastMCP server, streamable-HTTP on `127.0.0.1:8765`), not a
hand-rolled shim. Tool schemas handed to the LLM are derived from the server's own
`list_tools()` rather than written out a second time, so a signature can't silently drift from
its implementation.

### Measured MCP overhead

845 tool calls over the 7-day run added **25.2 s** wall clock versus 0.83 s for the bare
simulation — about **30 ms per round trip**. Negligible next to LLM latency (~1.5 s), but not
free, and the reason `get_state` returns all five zones in one call rather than making the
agent poll per zone.

### FR-2, and the fatal error it actually prevents

The clamp rejects non-numeric, NaN, infinite and out-of-range proposals, and enforces a 1.5 °C
minimum deadband. Two things about it are load-bearing and were found by breaking the run:

**A proposal that names only one setpoint can still be lethal.** The scripted controller
precooled to 22.0 °C at 05:00. At 06:00 the *occupied schedule* raised the heating setpoint to
22.2 °C underneath it — heating now exceeded cooling and EnergyPlus terminated:

```
** Severe ** DualSetPointWithDeadBand: Effective heating set-point higher than
             effective cooling set-point
**  Fatal ** Program terminates due to above conditions.
```

Clamping the proposal in isolation cannot catch this, because at 05:00 the pair was still
valid. So the clamp takes the zone's *current* setpoints as context and will move the side that
wasn't proposed, and — the actual fix — **it runs at write time on every one of the 672
timesteps**, not only on the 169 decision ticks. That is the only point where the effective
pair is known. A clamp that only guarded decisions would have shipped a run that dies on day 1.

**The cooling floor is 22.5 °C, not 22.0.** Enforcing the deadband can force heating down to
`cooling − 1.5`, and 22.5 − 1.5 = 21.0 is exactly the comfort floor. A lower cooling bound would
let the guard push heating below the band it exists to protect.

Coverage: 169 input pairs in a property check plus explicit cases for `None`, `"twenty"`, `NaN`,
`±inf`, ±1e9, and inverted pairs. No input produces an out-of-envelope output.

### Audit trail (FR-3)

SQLite, five tables (`runs`, `actions`, `timeseries`, `anomalies`, `eplus_errors`). `reason` is
`NOT NULL` and `log_action` raises on a blank one — an action the model cannot justify in one
line is not written at all. Explainability is enforced by the schema rather than by hoping the
prompt is obeyed. Timeseries rows are inserted batched at end of run, not 3360 times inside the
callback.

### Phase 2 exit criteria

| Check | Result |
|---|---|
| Tools exposed with `reason` advertised as required | pass |
| Clamp applies through the tool (900 °C → 25.0 °C, model told it was clamped) | pass |
| Blank reason and unknown zone rejected | pass |
| Full 7-day run driven entirely through MCP tool calls | pass |
| 169 decisions → 845 audit rows, 3360 timeseries rows | pass |
| 0 callback errors, 0 agent failures, exit code 0 | pass |
| Scripted controller result | **+3.24% facility / +12.74% HVAC, 0 comfort violations** |

That last row is the plumbing working, not intelligence — the controller is six lines of
if/else. It is the bar Phase 3's LLM has to justify itself against.

## Phase 3 — the LLM supervisor (2026-07-26)

### Provider layer

Three functions, not a class hierarchy, because the only thing that differs between providers is
request shape. `LLM_PROVIDER` selects one:

| value | reaches | notes |
|---|---|---|
| `openai` | Groq, Together, OpenRouter, vLLM | any OpenAI-compatible endpoint via `LLM_BASE_URL` |
| `gemini` | Google Generative Language API | needs schema conversion, see below |
| `ollama` | local Ollama | the venue-has-no-internet fallback |

Tool schemas come from the MCP server's own `list_tools()` rather than being written a second
time. Two hand-maintained copies of the same signature is how a tool silently stops matching.

**Gemini needs a schema sanitizer and the others do not.** FastMCP derives schemas from type
hints, so `float | None` arrives as `anyOf: [{type: number}, {type: null}]` carrying `title` and
`default`. Gemini's function declarations reject the unknown keys and cannot read the `anyOf`, so
optional arguments have to be collapsed to their non-null type and simply left out of `required`.
`sanitize_schema` does that recursively; the OpenAI-compatible path passes the schema through
untouched.

### The requirement conflict, recorded

The problem statement mandates an open-source LLM. Gemini is proprietary. The build ran on Gemini
first at the user's explicit direction, and then moved to Groq serving Llama 3.3 70B and
`openai/gpt-oss-120b`, which is what `docs/requirements.md` line 129 specified in the first place.
The provider layer exists so this stayed a two-line change in `.env`.

### What the first live run got wrong

The plumbing worked immediately: 102 decisions logged, **zero clamped**, every proposal inside the
envelope unaided. The control policy was the problem, and the audit trail's `reason` column is
what made it diagnosable rather than merely disappointing:

```
07-01 16:00  all zones  cool 22.5   "Lowering cooling setpoint to the minimum
                                     allowed to reduce energy consumption"
```

That is backwards. Lowering a cooling setpoint makes the chiller work harder. Two root causes,
both in the prompt rather than the model:

1. **The prompt never said which direction saves energy.** It described objectives and bounds and
   left the physics implicit, so the model inferred "lower setpoint" meant "less energy" and
   argued for it confidently.
2. **Each call was stateless.** With no view of its own previous move, the model reversed
   direction six times in six simulated hours: 25.0 → 24.0 → 23.9 → 23.9 → 22.5 → 25.0, each
   reversal separately justified.

### Prompt strategy

The system prompt is ~500 tokens and states, in order:

- **The direction that saves energy, first, before the objectives.** Raising the cooling setpoint
  saves; lowering it costs; the single legitimate reason to lower is comfort. This is stated as
  the most expensive mistake available, because it was.
- **Priorities, ranked**, so the model has a tie-break rule rather than a list of nice things:
  occupied comfort, then HVAC electricity, then load shifting.
- **The building's own behaviour**: occupancy comes from the payload and outranks the clock;
  thermal mass makes pre-cooling one to three hours ahead worthwhile and makes pre-cooling at
  03:00 waste.
- **A no-reversal rule that points at a specific column.** The state payload carries `you_set`,
  the agent's own previous setpoint per zone, so "do not reverse yourself" is checkable by the
  model rather than an aspiration.
- **A reason requirement that names what a reason must contain**: that zone's own temperature and
  occupancy. One sentence pasted across five zones was the observed failure, so the prompt rules
  it out explicitly.

The state payload is a fixed-width table, not JSON: floats to one decimal, no repeated keys,
~500 characters. It is sent once per decision, so its size is a real cost rather than a style
preference. `get_state` remains exposed as a tool for the model to re-query, but state is injected
into the prompt so the common case costs one round trip instead of two.

Two behaviours are pinned by tests rather than by hope: `test_prompt_states_which_direction_saves_energy`
asserts the direction sentences are present, and `test_previous_setpoint_is_shown_to_the_model`
asserts `you_set` renders per zone and shows a dash for zones never touched.

Verified on five scenarios with known-correct answers before spending a full run's tokens:

| scenario | before the rewrite | after |
|---|---|---|
| occupied, comfortable, 33 °C outside | lowered to 22.5 "to reduce energy" | raises to 25.0, cites saving |
| empty building, 02:00 | templated "pre-cooling" | 25.0, top of envelope |
| occupied at 25.8 °C | — | lowers to 23.5, cites comfort not energy |
| held 25.0, nothing changed | walked it down | no tool call at all |
| empty, 05:00, arrivals at 06:00 | pre-cooled at 00:15 | declines, holds 25.0 |

### Prompt latency management

The EnergyPlus callback is synchronous: the simulation clock is stopped while Python runs. The
sim itself is free (0.83 s for 7 days, 0.0016 ms median callback), so **LLM latency is the entire
time budget**. Four mechanisms keep it bounded:

**Decouple decision cadence from control cadence.** The LLM decides on a supervisory cadence; the
deterministic controller applies the last decision on all 672 timesteps. Setpoints persist between
decisions, so a slow model degrades resolution rather than stalling the clock.

**Measured latency drives the cadence, not the reverse.**

| model | median per decision | notes |
|---|---|---|
| `gemini-flash-latest` | 19.9 s | thinking tokens dominate; unusable at hourly cadence |
| `llama-3.3-70b-versatile` | 0.99 s | |
| `openai/gpt-oss-120b` | ~1.4 s | |

**A hard timeout, and no unbounded waits.** `LLM_TIMEOUT_S` bounds connect and read. A timeout is
a failure like any other and takes the degradation path rather than blocking the callback.

**Rate limits are treated as queueing, not as faults.** This is the non-obvious one. Free tiers
meter the loop hard and each provider states its limit differently: Gemini counts requests per
minute, Groq counts *tokens* per minute and per day. A run makes 85–169 decisions, so 429 is the
normal case. `_post_retrying` honours the delay the provider asks for, read from a `retry-after`
header, Gemini's structured `RetryInfo`, or Groq's prose, and `LLM_MIN_INTERVAL_S` paces requests
so a request is not spent discovering the window is shut. Without this, three consecutive rate
limits tripped the three-strikes rule and degraded a run that had nothing wrong with it — which is
exactly what happened on the first Groq attempt: 9 real decisions, then 160 hours of rule-based
control.

**The token budget sets the achievable cadence.** Measured at 1509 prompt + ~260 completion ≈
1770 tokens per decision, against published free-tier daily caps:

| model | tokens/day | decisions affordable | hourly run (169) fits? |
|---|---|---|---|
| `llama-3.3-70b-versatile` | 100K | ~60 | no |
| `openai/gpt-oss-120b` | 200K | ~115 | no |
| `llama-3.1-8b-instant` | 500K | ~290 | yes, but an 8B model reasons worse |

Hourly cadence over 7 days is not reachable on a free tier with a competent model. The submission
run therefore uses a 2-hour cadence (85 decisions, ~145K tokens), which fits with margin. This is
a quota constraint, not a design preference, and it is recorded here rather than presented as a
choice.

### Degradation path (FR-2)

Every failure produces a safe setpoint rather than an exception or, worse, silence:

| failure | behaviour |
|---|---|
| provider raises or times out | safe default staged for every zone, tagged `fallback` |
| empty response, no tool call, no text | same, and the `finishReason` is logged |
| tool call with a blank `reason` | dropped before it reaches the tool, counted as a failure |
| every proposal rejected | fallback, strike counted |
| all calls are explicit holds | counted as a decision, no fallback, no strike |
| 3 consecutive failures | stop calling the provider, rule-based for the rest of the run |
| a success after failures | strike count clears |

The second-to-last row was learned from Llama, which signals "leave this zone alone" by calling
`set_setpoint` with both setpoints null rather than by staying silent. Treated naively that reads
as five rejections, so a building that was already comfortable for three consecutive hours would
have degraded the run precisely because the model was doing the right thing.

`tests/test_degradation.py` covers all of it with the provider monkeypatched: 14 checks, no LLM
and no EnergyPlus required.

### Phase 3 results (measured, 2026-07-26)

Submission run: `openai/gpt-oss-120b` via Groq, 7 simulated days, 2-hour supervisory cadence,
85 decisions, identical IDF and weather to the baseline.

| | baseline | AI | change |
|---|---|---|---|
| Total building electricity | 920.23 kWh | 889.46 kWh | **−3.34%** (−30.77 kWh) |
| HVAC electricity | 233.85 kWh | 203.08 kWh | **−13.16%** (−30.77 kWh) |
| Peak demand | 18.333 kW | 17.423 kW | **−4.96%** |
| Comfort violations (occupied) | 0 | 2 | +2 |
| Comfort degree-hours (occupied) | 0.00 | 0.01 | +0.01 |

Run health:

| | |
|---|---|
| LLM calls / failures | 85 / **0** |
| Degraded to rule-based | **no** |
| Setpoint reversals | **0** |
| Write-time clamp events | **0** |
| Callback errors | 0 |
| Median callback | 0.0019 ms |
| Median LLM latency | 1.3 s (net of a 979 s deliberate rate-limit wait) |
| Wall clock | 1094 s, of which 1093 s is the agent |

**The two comfort violations are real and should not be rounded away.** Occupied temperature
dipped to 20.98 °C against a 21.0 °C floor: 0.02 °C for two timesteps, 0.01 degree-hours in
total. The baseline holds zero. It is a marginal breach rather than a comfortable claim of
parity, and the honest framing is that the AI run bought 3.34% for a hair of comfort the
baseline did not spend.

**Against the fixed-rule ceiling.** Phase 2 measured the best hand-written rule at +3.24%
facility / +12.74% HVAC with zero violations. The LLM run reaches +3.34% / +13.16% and also
takes 0.91 kW off the peak, which the fixed rule did not. So the model edges a good static
policy rather than transforming the result, and it does so while writing a defensible sentence
for every change. On a single week of Chicago July weather that margin is thin enough that it
should be described as competitive with a tuned rule, not as a decisive win over it. The
argument for the LLM is that it generalises to conditions nobody wrote a rule for, and that
claim is not proven by one week.

**Zero clamps and zero reversals are the prompt's result, not the safety layer's.** The clamp
was ready on all 672 timesteps and never had to act, and the model never contradicted its own
previous move. Both were failure modes in the first live run.

## Log handling

EnergyPlus is verbose by design. A 7-day run at a 15-minute timestep writes `eplusout.eso`,
`.mtr`, `.mtd`, `.audit`, `.err` and an HTML table set — tens of megabytes, most of it numeric
detail nobody asked for. The technical approach is to **never put simulation logs in a prompt**.

**Read structured state, do not parse output files.** Values come from the EMS API by handle
(`get_variable_value`, `get_meter_value`) while the simulation runs. There is no log parsing on
the hot path, so log volume has no effect on latency, token cost, or correctness. This is also why
the loop can be live at all: the output files are not complete until the run ends.

**Compact at the source.** The per-decision payload is a ~500-character fixed-width table covering
five zones, outdoor conditions, both meters and the schedule's own intent. It does not grow with
run length. Sending the equivalent JSON would roughly triple it, and against a 12,000 tokens/minute
ceiling that is the difference between a run completing and a run degrading.

**Write the bulk out of band.** The 3360 timeseries rows are batched into SQLite once at end of
run rather than inserted 3360 times inside the callback, and the CSV trace is written once. Only
per-decision rows go through the audit path while the sim is live.

**Surface errors, not their volume.** EnergyPlus severe and fatal messages are raised through
`issue_severe`/`stop_simulation` and recorded in the `eplus_errors` table with severity and text.
When a handle fails to resolve, the run stops loudly at the first opportunity with the offending
names rather than retrying a wrong name 672 times and finishing with an empty trace and exit
code 0. FR-6, which would let the model read those rows and propose an IDF-level fix, is the one
consumer of log content that is planned to reach the LLM, and it is scoped to extracted error text
rather than raw files.
