# 7. Results

## Headline

Seven simulated days, 1 to 7 July, Chicago O'Hare TMY3, five-zone office. Baseline and AI run
share the same IDF, the same weather file and the same schedules. The only difference is that
the AI run writes setpoints.

| | Baseline | AI | Change |
|---|---|---|---|
| Total building electricity | 920.23 kWh | 889.46 kWh | **-3.34%** |
| HVAC electricity | 233.85 kWh | 203.08 kWh | **-13.16%** |
| Peak demand | 18.333 kW | 17.423 kW | **-4.96%** |
| Comfort violations (occupied) | 0 | 2 | +2 |
| Comfort degree-hours (occupied) | 0.00 | 0.01 | +0.01 |

Run configuration: `openai/gpt-oss-120b` via Groq, 2-hour supervisory cadence, 85 decisions.

Run health:

| | |
|---|---|
| LLM calls / failures | 85 / **0** |
| Degraded to rule-based | **no** |
| Setpoint reversals | **0** |
| Write-time clamp events | **0** |
| Callback errors | 0 |
| Median callback | 0.0019 ms |
| Median model latency | 1.3 s, net of 979 s deliberate rate-limit waiting |

Reproduce:

```powershell
.venv\Scripts\python.exe main.py metrics runs/ai_7day --against runs/baseline
```

Both traces are committed to the repository.

---

## Methodology

**The baseline is defined by absence, not by configuration.** In `baseline` mode the control
function returns no controls and the write loop performs no actuator writes at all. It is not a
different policy; it is the same code path with writing removed. A test asserts that a baseline
run produces setpoints identical to the IDF schedule, so the comparison cannot drift.

**Two energy figures are always reported.** `total_kwh` includes lights and plug loads, which
are schedule-driven and byte-identical in both runs. They dilute the percentage: HVAC is only
25.4% of this building's electricity, so a 13.16% HVAC saving becomes 3.34% at the meter.
Quoting only the HVAC figure overstates the achievement, quoting only the facility figure hides
it, so both appear everywhere.

**Comfort is scored during occupied timesteps only**, 1100 of them in this run. An empty zone
has no comfort requirement and counting it would reward the controller for conditioning an
empty room.

**The comfort band is 21.0 to 25.0 C**, derived from the baseline's own occupied range of 22.2
to 23.9 C. The baseline therefore passes with zero violations, and any AI violation is caused
rather than inherited.

**Energy reconciles to EnergyPlus's own report within 0.09%.** Meters are read rather than
variables, because variables report per HVAC sub-timestep and undercount by roughly half at the
zone timestep. `Electricity:Facility` is summed from `Electricity:Building`,
`Electricity:HVAC` and `Electricity:Plant`, since the Facility meter handle does not resolve in
EnergyPlus 26.1.0.

---

## What the numbers do and do not show

### The two comfort violations are real

Occupied temperature dipped to 20.98 C against a 21.0 C floor: 0.02 C for two timesteps, 0.01
degree-hours in total. The baseline holds zero. The honest statement is that the saving cost a
hair of comfort the baseline did not spend, not that comfort was maintained identically.

### Against the fixed-rule ceiling

Before attaching a model, a hand-written rule was measured as an upper reference:

| Policy | Total | HVAC | Violations |
|---|---|---|---|
| Cooling 25.0 during occupied hours | +3.24% | +12.74% | 0 |
| Cooling 24.5 during occupied hours | +1.85% | +7.30% | 0 |
| 25.0 plus pre-cooling 04:00 to 06:00 | +3.26% | +12.82% | 0 |
| Bang-bang on zone temperature | -0.35% | -1.39% | 0 |
| **LLM, 2-hour cadence** | **+3.34%** | **+13.16%** | 2 |

The model edges the best static rule by 0.10 percentage points at the meter and 0.42 on HVAC,
and additionally takes 0.91 kW off the peak, which no fixed rule did. On a single week of
Chicago July weather that margin is thin. **The correct description is competitive with a tuned
rule, not a decisive win over one.**

The argument for a language model is that it generalises to conditions nobody wrote a rule for,
and adapts without a control engineer editing thresholds. One week does not demonstrate that.
Demonstrating it needs multiple climates and seasons, which is the obvious next experiment.

### The model converged and then held

Eighty-five decisions produced 21 logged actions. The model raised cooling to the top of the
envelope early and then largely held, which is correct behaviour and is what the no-reversal
rule was added to produce. It also means the resulting policy resembles the fixed rule it is
being compared against, which is part of why the margin is small.

---

## How this result was reached

Worth recording, because the first live run was much worse and the difference was entirely in
the prompt.

**First run: 102 decisions, zero clamps, and a bad policy.** Every proposal was inside the
envelope unaided, so the safety layer never fired. The control policy was still wrong, and the
audit trail's `reason` column is what made it diagnosable:

```
07-01 16:00  all zones  cool 22.5   "Lowering cooling setpoint to the minimum
                                     allowed to reduce energy consumption"
```

Lowering a cooling setpoint makes the chiller work harder. Two causes, both in the prompt:

1. The prompt never stated which direction saves energy, so the model inferred it and inferred
   wrong, then argued for it confidently.
2. Each call was stateless, so the model could not see it was undoing itself. It reversed
   direction six times in six simulated hours.

**The fix was verified before spending a run's tokens** on five scenarios with known-correct
answers:

| Scenario | Before | After |
|---|---|---|
| Occupied, comfortable, 33 C outside | Lowered to 22.5 "to reduce energy" | Raises to 25.0 |
| Empty building, 02:00 | Templated pre-cooling | 25.0, top of envelope |
| Occupied at 25.8 C | n/a | Lowers to 23.5, citing comfort not energy |
| Held 25.0, nothing changed | Walked it down | No tool call at all |
| Empty, 05:00, arrivals at 06:00 | Pre-cooled at 00:15 | Declines, holds 25.0 |

The resulting run had zero clamps and zero reversals. Both were failure modes before.

---

## Timing

| | |
|---|---|
| 7-day baseline simulation | 0.83 s |
| Median callback | 0.0016 ms |
| MCP round trip | ~30 ms |
| Full AI run wall clock | 1094 s, of which 1093 s is the agent |

The simulation is effectively free. Model latency and provider rate limits are the entire time
budget, which is why control runs on a supervisory cadence rather than per timestep.

---

## Known limits of this result

- **One week, one climate, one building.** No seasonal or climate generalisation is
  demonstrated.
- **Two-hour cadence, not hourly.** Hourly is not reachable on a free tier with a capable
  model. See [Configuration](03-configuration.md#token-budget-and-cadence).
- **Single run per configuration.** The model runs at temperature 0.2, not 0, so results are
  not bit-reproducible. No variance across repeated runs has been measured.
- **Occupancy is known exactly**, because the simulation provides it. A real building would
  need occupancy sensing, and the controller's advantage may depend on that signal's quality.
- **No carbon or peak-price signal** is wired in yet, so load shifting is judged on energy
  alone.
