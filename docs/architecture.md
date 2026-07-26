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
| Phase-0 bang-bang (`--mode hardcoded`) | −0.17% | −0.66% | 0 | 0.00 |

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

## Prompt strategy

*(Phase 3)*

## Log handling

*(Phase 3–4)*
