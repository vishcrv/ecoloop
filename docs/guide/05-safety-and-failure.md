# 5. Safety and failure handling

The governing assumption is that the model will eventually propose something wrong, return
nothing, or not return at all, and that none of those may harm the building or stop the run.

## Two clamps, not one

The validator runs at two distinct points, and the second one is the one that actually saves
you.

**At decision time**, inside the `set_setpoint` tool. Bounds the proposal, rejects non-numeric
and non-finite values, enforces the deadband, and returns the result to the model so it learns
it was clamped rather than repeating the mistake.

**At write time**, on every one of the 672 timesteps, immediately before the actuator write.

The second exists because of a real failure. A controller pre-cooled to 22.0 C at 05:00. At
06:00 the occupied schedule raised the *heating* setpoint to 22.2 C underneath it. Heating now
exceeded cooling and EnergyPlus terminated:

```
** Severe ** DualSetPointWithDeadBand: Effective heating set-point higher than
             effective cooling set-point
**  Fatal ** Program terminates due to above conditions.
```

Clamping the proposal in isolation cannot catch this, because at 05:00 the pair was still
valid. The danger appeared later, from a schedule change the controller did not make. Only a
write-time guard sees the effective pair.

## What the validator does

`safety.clamp(cooling, heating, current_cooling, current_heating)` returns a result carrying
the final pair, whether anything changed, and a human-readable note.

| Input | Behaviour |
|---|---|
| Out of range | Clamped to the envelope bound |
| `None` | Left unchanged, the other side is still validated |
| Non-numeric (`"twenty"`, `[]`, `{}`) | Coerced to `None` |
| `NaN`, `+inf`, `-inf` | Coerced to `None` |
| Pair closer than `MIN_DEADBAND_C` | Heating moved down, or cooling up |
| Only one side proposed | The other is filled from the live value before checking the deadband |

Coverage is a 169-pair property check plus explicit cases for every malformed input above. No
input produces an out-of-envelope output.

The write-time clamp compares against **the schedule's own intent**, read from the
`Schedule Value` output variable, not against the observed thermostat setpoint. The observed
setpoint reflects our own writes, so clamping against it makes the guard read its own prior
output and oscillate. That was a real bug.

## The degradation path

```mermaid
flowchart TD
    A["decision due"] --> B{"provider responds?"}
    B -->|"no: error or timeout"| F["stage safe default<br/>tag action_source=fallback"]
    B -->|yes| C{"tool calls?"}
    C -->|"none, but text"| H["deliberate hold<br/>no fallback, no strike"]
    C -->|"none, no text"| F
    C -->|yes| D{"reason present?"}
    D -->|no| F
    D -->|yes| E{"all setpoints null?"}
    E -->|yes| H
    E -->|no| G["clamp, stage, audit"]
    G --> I{"anything accepted?"}
    I -->|yes| J["clear strike count"]
    I -->|no| F
    F --> K{"3 consecutive?"}
    K -->|yes| L["stop calling the provider<br/>rule-based for the rest of the run"]
    K -->|no| M["continue"]
```

Full behaviour table:

| Failure | Response |
|---|---|
| Provider raises | Safe default staged for every zone, tagged `fallback` |
| Provider times out | Same. `LLM_TIMEOUT_S` bounds connect and read. |
| Empty response, no tool call, no text | Same, and the `finishReason` is logged |
| Tool call with a blank `reason` | Dropped before reaching the tool, counted as a failure |
| Every proposal rejected | Fallback, strike counted |
| All calls are explicit holds | Counted as a decision. No fallback, no strike. |
| Text explanation with no tool call | Counted as a decision |
| Rate limited (429) | Retried up to 6 times honouring the provider's stated delay. Not a strike. |
| 3 consecutive failures | Provider abandoned, rule-based control for the remainder |
| A success after failures | Strike count cleared |

### Two rows worth explaining

**"All calls are explicit holds" is not a failure.** Llama signals "leave this zone alone" by
calling `set_setpoint` with both setpoints null rather than by staying silent. Read naively
that is five rejected calls, so a building that was already comfortable for three consecutive
decisions would have degraded the run precisely because the model was doing the right thing.

**A rate limit is queueing, not a fault.** Free tiers meter this loop hard and a run makes 85 to
169 decisions, so 429 is the normal case. An early version counted three consecutive rate
limits as three model failures and degraded a run that had nothing wrong with it: 9 real
decisions followed by 160 hours of rule-based control, reported with exit code 0.

## Safe defaults are the baseline's own values

`SAFE_COOL_C` and `SAFE_HEAT_C` default to 23.9 and 22.2, which are the baseline schedule's
occupied values. A total agent failure therefore degrades to exactly the behaviour being
benchmarked against, rather than to something new and unvalidated.

## Explainability is enforced by the schema

`actions.reason` is `NOT NULL`, and `log_action` raises on a blank one. An action the model
cannot justify in one line is never written at all. This is enforced by the database rather
than by hoping the prompt is obeyed.

The audit trail also records both intent and outcome. `proposed_*` is what the model asked for,
`final_*` is what the decision-time clamp produced, and `applied_*` is what EnergyPlus actually
received, which can differ again because the write-time clamp runs later. Without the third the
log can contradict the building.

## Loud failure

A run that logs zero timesteps is a failure regardless of what EnergyPlus reports. When handles
cannot be resolved and the data is ready, meaning the names are wrong rather than early,
Eco-Loop issues a severe error, requests a stop, and names the offending handles. The
alternative, which this project shipped once, is retrying a wrong name 672 times and exiting 0
with an empty trace, after which metrics are happily computed over nothing.

## Verifying all of this

```powershell
.venv\Scripts\python.exe tests\test_safety.py
.venv\Scripts\python.exe tests\test_degradation.py
```

`test_degradation.py` monkeypatches the provider to raise, hang past the timeout, return prose
with no tool call, return a blank reason, and oscillate. Fifteen checks, no LLM and no
EnergyPlus required.
