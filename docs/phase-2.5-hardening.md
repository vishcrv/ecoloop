# Phase 2.5: hardening backlog before the LLM lands

A deep read of the Phase 0 to 2 codebase, with every finding reproduced against the running system
rather than inferred. Four defects are severe enough to corrupt the savings claim or the audit
trail, and all four are cheaper to fix now than after an LLM is sitting on top of them.

Each item below carries the evidence, an investigation prompt, and a fix prompt. The prompts are
written to be pasted directly into a fresh session.

**Goal: close P0 and P1 before starting Phase 3.** P2 items are Phase 3 work by nature and are
listed so they are not rediscovered later.

| # | Finding | Severity | Effect if shipped |
|---|---|---|---|
| 1 | Actuator latch destroys the overnight setback | P0 | FIXED. Correctness: a schedule is overridden indefinitely. +3.2% HVAC in a January week, negligible in July |
| 2 | Decision cadence depends on host timezone | P0 | FIXED. Was non-reproducible; decisions fired at :30 not :00 |
| 3 | Audit trail records the staged value, not the written one | P0 | FIXED. FR-3 log could disagree with the building |
| 4 | Handle-resolution failure reports success | P0 | FIXED. Was exit 0 with zero rows |
| 5 | Comfort band defined in three places, env vars read by nobody | P1 | FIXED. config.py is the single source |
| 6 | `action_source` is always `llm` | P1 | FIXED. set on shared state per run |
| 7 | `energy_delta` / `comfort_delta` never populated | P1 | FIXED. backfilled against baseline |
| 8 | Peak demand hardcodes a 900-second timestep | P1 | FIXED. derived from the trace |
| 9 | Zone exclusion affects comfort only, not energy | P1 | FIXED by stating the limit; HVAC is metered plant-wide |
| 10 | `hardcoded` mode proposes 26.0 above the 25.0 ceiling | P1 | FIXED. proposes inside the envelope |
| 11 | No agent timeout or consecutive-failure fallback | P2 | Phase 3 robustness requirement |
| 12 | MCP client has no reconnect and no connect guard | P2 | One transport blip ends the run's agency |
| 13 | Assorted smaller gaps | P2 | See section |

---

## P0-1. The heating actuator latches and destroys the night setback  [FIXED]

The controller silently overrides a thermostat schedule it never intended to touch, and keeps
overriding it for the rest of the run. Nothing in the test suite caught it.

**Correction to an earlier version of this document.** The first draft attributed +18.8% HVAC
energy to this bug. That was a misattribution: the probe policy used to expose the latch also
pinned cooling at 22.5 °C all day, and that, not the latch, accounted for the extra energy.
Isolating the latch by toggling only `reset_actuator` in an otherwise identical build gives the
real figures below.

### Evidence

`Zone Temperature Control` actuators, once written, hold their value until explicitly released.
The FR-2 deadband guard writes the heating setpoint only when it needs to resolve a collision.
That single write then overrides the thermostat schedule for the remainder of the run.

A probe run staging cooling at 22.5 °C produced:

```
heating setpoint values seen across the run : ['16.7', '21.0', '22.2']
baseline heating setpoint values            : ['16.7', '22.2']

sim_time      temp   heat_sp  cool_sp  occupants
07-01 06:00   20.40    16.7     22.5      0.0     <- schedule still in control
07-01 06:15   21.99    22.2     22.5      0.0     <- occupied schedule takes over
07-01 06:30   21.18    21.0     22.5      0.0     <- deadband guard writes 21.0
07-04 23:15   22.51    21.0     22.5      0.0     <- still 21.0, three days later, unoccupied
07-05 00:30   22.49    21.0     22.5      0.0     <- setback to 16.7 never returns
```

The building is held at 21.0 °C every night and all weekend instead of setting back to 16.7 °C.

Isolated cost, same policy and same build, toggling only `reset_actuator`:

```
July week     latched 277.92 kWh HVAC   released 278.11 kWh HVAC   -0.07%   (noise)
January week  latched  69.32 kWh HVAC   released  67.15 kWh HVAC   +3.23%
```

In July the lost setback costs almost nothing, because Chicago summer nights rarely call for
reheat. In January it costs 3.2% of HVAC energy. The severity is therefore about correctness
and seasonal risk rather than the headline July number: the run currently used for the savings
claim is barely affected, but a shoulder-season or winter week, which the submission plan
contemplates adding, would be.

Only five write-time clamps were counted across 3360 writes, which was the tell: after the
first clamp per zone the latched value satisfies the deadband, so the guard stops firing while
the override silently persists.

`pyenergyplus.datatransfer` provides the release mechanism, which the code never calls:

```python
def reset_actuator(self, state, actuator_handle) -> None:
    """Resets the actuator internally to EnergyPlus. This allows subsequent calculations
    to be used for the actuator instead of the externally set actuator value."""
```

### Investigation prompt

```
In ecoloop/runner.py, the E+ `Zone Temperature Control` actuators latch: a value written once
persists until reset_actuator() is called. Confirm the exact semantics before changing anything.

1. Write a probe that, for one zone, writes the heating actuator at a single timestep and then
   never writes it again. Log `Zone Thermostat Heating Setpoint Temperature` for the rest of the
   run. Confirm it never returns to the schedule value.
2. Repeat with api.exchange.reset_actuator(state, handle) called on every timestep where we do
   not intend to override. Confirm the schedule value returns on the next timestep.
3. Determine whether the same latch applies to the cooling actuator. In `ai` mode cooling is
   written every timestep so the latch is invisible; check what happens across a timestep where
   no cooling value is staged.
4. Check whether reset_actuator on an already-reset actuator is safe to call repeatedly, and
   what it costs. It will run 672 x 5 x 2 times per run.
5. Quantify the damage: run the current build and a reset-aware build with an identical policy
   and report facility kWh, HVAC kWh, and the set of heating setpoint values observed.

Report findings before writing the fix. Do not change control logic while investigating.
```

### Resolution

Fixed. `on_timestep` now puts every actuator into an explicit state on every timestep: overridden
with a validated value, or released with `reset_actuator`. The clamp's reference values changed
too, from the observed thermostat setpoints to the `Schedule Value` of `Clg-SetP-Sch` and
`Htg-SetP-Sch`. Reading the observed value meant clamping against a number the controller itself
had written a timestep earlier, which made the guard oscillate once releases were introduced;
the schedule's intent is stable and is the honest definition of what the baseline would do.

Measured: `reset_actuator` costs 2.6 microseconds and is a no-op on an actuator that was never
set, verified by a run whose trace is identical to one with no actuation at all.

Regression guarded by `test_actuators_are_released_not_latched` and
`test_baseline_setpoints_match_the_schedule_exactly` in `tests/test_runner.py`. Baseline is
unchanged at 920.23 kWh, which is the invariant that proves the fix did not move the yardstick.

### Fix prompt (as executed)

```
Fix the actuator latch in ecoloop/runner.py.

Requirement: at every timestep, each zone's cooling and heating actuators must be in exactly one
of two states, chosen explicitly: overridden with a validated value, or released so the IDF
schedule governs. There is no third "whatever was written earlier" state.

Implementation:
- In on_timestep, after computing `final` from safety.clamp, call
  ex.set_actuator_value(...) when the corresponding value is not None, and
  ex.reset_actuator(...) when it is None. Do this for both cooling and heating, every timestep,
  for every zone in self.zones, including zones the controller did not mention.
- Baseline mode must reset both actuators on every timestep, so it is provably identical to an
  unactuated run.
- Track a counter of resets vs overrides per run and surface it in report().

Regression test in tests/test_runner.py:
- Assert that a run whose policy writes heating exactly once still shows the unoccupied heating
  setpoint (16.7) in the trace after that write. The current build shows only [16.7, 21.0, 22.2]
  with 21.0 absorbing every subsequent night; the fixed build must return to 16.7 overnight.
- Assert that `--mode baseline` produces a trace whose heating and cooling setpoint columns are
  exactly equal to a run with no callback registered at all. This is the strongest available
  statement that baseline is untouched, and it is the foundation of the savings claim.

After fixing, re-run the baseline, the hardcoded mode, and the fixed-policy ceiling probe, and
update the tables in README.md and docs/architecture.md with the corrected numbers.
```

---

## P0-2. Decision cadence depends on the host timezone  [FIXED]

### Evidence

`ControlLoop._due` buckets on `int(dt.timestamp())`. `dt` is a naive datetime built from the
EnergyPlus sim clock, and `datetime.timestamp()` on a naive value interprets it as local time.
The bucket boundaries therefore move with the machine's UTC offset.

On this machine (UTC+05:30):

```
datetime(2013,7,1,0,0).timestamp() % 3600  ->  1800

decisions fired at: ['00:15', '00:30', '01:30', '02:30', '03:30', '04:30', '05:30', '06:30'] ...
aligned to the hour? False
```

Decisions fire at half past every hour. A precool policy written for 04:00 to 06:00 actually runs
04:30 to 06:30. On a UTC machine the same code fires on the hour, so results are not reproducible
across machines, which matters for a submission judged partly on reproducibility.

### Resolution

Fixed. `_due()` now buckets on elapsed seconds from a fixed `_EPOCH = datetime(1970, 1, 1)`
rather than through `dt.timestamp()`. Guarded by `test_cadence_is_timezone_independent`, which
asserts every decision after the first lands on a cadence boundary and that the fire times are
identical under UTC, Asia/Kolkata and America/Denver.

The decision count is unchanged at 169, confirming this was an alignment bug rather than a
throughput one. The precool policy now runs 04:00-06:00 as written instead of 04:30-06:30,
which moved its measured result from +3.29% to +3.26% facility.

### Investigation prompt

```
ecoloop/runner.py `_due()` buckets the supervisory cadence using int(dt.timestamp()). dt is a
naive datetime derived from the EnergyPlus simulation clock, so .timestamp() applies the host
timezone.

1. Print the fire times for a simulated day under three settings: the machine's own timezone,
   TZ=UTC, and TZ=Asia/Kolkata (UTC+05:30). Confirm they differ.
2. Confirm the decision COUNT is unchanged (169 over the 7-day run) while the alignment moves,
   so this is a correctness bug rather than a throughput one.
3. Check whether any other code path converts a sim-clock datetime to an absolute time. Search
   for .timestamp(), time.mktime, and astimezone across ecoloop/.
4. Decide whether the sim clock should carry tzinfo=UTC everywhere, or whether bucketing should
   avoid absolute time entirely. Note that the sim clock is a *simulated* wall clock with no
   real timezone, so attaching a real one is arguably wrong in principle.

Report the recommendation before changing code.
```

### Fix prompt

```
Make the supervisory cadence independent of the host timezone, in ecoloop/runner.py.

The simulation clock is a simulated wall clock with no real timezone, so it must never be
converted through local time. Replace the bucket computation in `_due()` with an offset from a
fixed epoch:

    _EPOCH = datetime(1970, 1, 1)
    bucket = int((dt - _EPOCH).total_seconds()) // (self.cadence_minutes * 60)

Add a test in tests/test_runner.py that drives _due() across one simulated day at 15-minute
steps and asserts every fire time after the first lands exactly on a cadence boundary
(minute % cadence_minutes == 0). Run it under at least two TZ environment values to prove the
result no longer moves.

While here, document the off-by-one that is NOT a bug: the run spans 07-01 00:15 to 07-08 00:00
because timesteps are labelled by their end time, so 169 decisions is correct for 168 hours.
```

---

## P0-3. The audit trail records the staged value, not what was written  [FIXED]

### Evidence

`set_setpoint` runs the clamp and writes an `actions` row from that result. The write-time clamp
in `on_timestep` then runs again against the live setpoint pair and can change the values before
they reach EnergyPlus. Nothing records the second clamp.

Reproduced: staging cooling 22.5 against a live heating setpoint of 22.2 gives

```
{'cooling': 22.5, 'heating': 21.0, 'was_clamped': True,
 'note': 'deadband 0.30 < 1.5: heating 22.20 -> 21.00'}
```

The `actions` row for that decision says heating was untouched. The building saw heating move
to 21.0. For a deliverable whose whole point is explainability, the log contradicts the plant.

### Resolution

Fixed with option (a) from the investigation, chosen because one row per decision is the shape
the dashboard table wants.

`actions` gains `applied_cooling`, `applied_heating`, `applied_note` and `applied_at`. The
existing decision row keeps recording intent: what the model proposed, its reason, and the
decision-time clamp. `db.record_applied` then attaches the pair EnergyPlus actually received to
the most recent decision for that zone that is not yet marked applied. When a change originates
from the write-time guard with no decision behind it, a standalone row is inserted instead,
tagged with the mode and carrying its own reason.

Written only when the applied pair changes, not on all 672 timesteps, so a seven-day run still
produces 845 rows rather than 3360. An `ALTER TABLE` migration runs on connect, because
`CREATE TABLE IF NOT EXISTS` will not add columns to a database an earlier build already wrote.

Guarded by `test_audit_trail_records_what_the_plant_received`, which stages a cooling value that
collides with the occupied heating schedule and asserts the log records the heating move:

```
applied audit ok: proposed cooling 22.5, applied 22.5/21.0
                  (deadband 0.30 < 1.5: heating 22.20 -> 21.00)
```

### Investigation prompt

```
The FR-3 audit trail in ecoloop/db.py is written by ecoloop/mcp_server.py at decision time, but
the value actually written to EnergyPlus is produced by a second safety.clamp call at write time
in ecoloop/runner.py on_timestep. These can differ.

1. Instrument both clamp sites for one AI-mode run. Produce a table of every case where the
   write-time result differs from the staged result, with sim_time, zone, and both values.
2. Quantify how often this happens per run and under what conditions (occupied transitions,
   schedule changes, precool windows).
3. Decide where the audit row should be written. Options to evaluate, with trade-offs:
   a. Keep the decision-time row and add a second row or an UPDATE when the write-time clamp
      alters the value.
   b. Move audit writing entirely to write time, so it always reflects the plant. Note this
      would produce 672 rows per zone rather than one per decision, so it needs a "changed
      since last timestep" filter.
   c. Keep the decision row as the LLM's intent and add a separate `applied_setpoints` table.
4. Whichever option is chosen, the requirement is that a reader of the log can reconstruct what
   the building actually did, and can still see what the model proposed and why.

Report a recommendation with row-count estimates before implementing.
```

### Fix prompt

```
Make the audit trail reflect what EnergyPlus actually received.

Keep `actions` as the record of intent: what the model proposed, its reason, and the
decision-time clamp result. That is the explainability artifact and its one-row-per-decision
shape is what the dashboard table wants.

Add the applied truth on top:
- Extend `actions` with `applied_cooling`, `applied_heating`, and `applied_note`, populated by
  the write-time clamp for the timestep at which the decision first took effect.
- In ecoloop/runner.py, when the write-time clamp changes a value relative to what was staged,
  call a new db.record_applied(run_id, sim_time, zone, ...) that updates the most recent open
  action row for that zone, or inserts a row tagged action_source='write_time_clamp' when the
  change originates from the guard rather than from a decision.
- Do not write a row on every timestep. Only write when the applied pair differs from the pair
  applied at the previous timestep.

Add to tests/test_mcp_roundtrip.py: stage a cooling value that collides with the occupied
heating schedule, then assert the audit trail contains the heating move to 21.0 with a note
explaining it. Today no row records that change.
```

---

## P0-4. A handle-resolution failure reports success  [FIXED]

### Evidence

Running with a zone name that does not exist in the IDF:

```
[callback error] RuntimeError: handles never resolved: ['NO-SUCH-ZONE/temp', ...]
B) bad zone -> exit_code: 0  errors: 672  rows: 0  trace: None
```

`_resolve` raises, `on_timestep` catches it because nothing may propagate into EnergyPlus,
`handles` stays `None`, and the same failure repeats every timestep. Only the first five print.
EnergyPlus completes normally, the process exits 0, and the run produces no data. A typo in a
zone name or a schedule rename in the IDF yields a clean-looking run with an empty trace.

### Resolution

Fixed. On a permanent failure the loop records a `failure_reason`, calls `issue_severe` so the
message lands in the `.err` file, calls `stop_simulation`, and stops retrying. `runner.run()`
returns `failed: True` with the reason, and `main.py` exits non-zero. A separate guard catches
the general case: a run that logged zero rows is a failed run whatever EnergyPlus's exit code
says. Guarded by `test_bad_handle_fails_loudly`.

### Investigation prompt

```
In ecoloop/runner.py, a permanent handle-resolution failure currently produces a run that exits
0 with zero logged rows.

1. Reproduce with zones=("NO-SUCH-ZONE",) and confirm exit_code 0, errors 672, rows 0.
2. Establish the correct distinction between a transient failure (data not ready yet, which is
   expected during warmup and sizing) and a permanent one (the name is wrong). _resolve already
   makes this distinction via api_data_fully_ready; verify it is reliable across sizing periods
   by logging kind_of_sim and current_environment_num at each attempt.
3. Determine how to abort a run from inside a callback. EnergyPlus cannot be told to stop by
   raising. Check whether api.runtime.stop_simulation(state) exists in 26.1.0 and whether it is
   safe to call from this callback.
4. Decide the failure contract: does runner.run() raise, or return a report with a failure flag?
   The CLI and the tests both consume this, so pick one and apply it consistently.

Report before implementing.
```

### Fix prompt

```
Make permanent failures loud in ecoloop/runner.py.

- Track consecutive permanent resolution failures. On the first one, record the missing handle
  names on the loop object and stop retrying: retrying a wrong name 672 times produces noise,
  not resilience.
- Call api.runtime.stop_simulation(state) if available in this EnergyPlus version, so the run
  ends promptly rather than simulating a week with no control.
- runner.run() must return a report with `"failed": True` and a `"failure_reason"` string, and
  main.py must exit non-zero when that flag is set. Never report exit_code 0 for a run that
  produced no rows.
- Add a guard in runner.run(): if the loop produced zero rows but EnergyPlus exited 0, that is
  itself a failure. Surface it.

Test in tests/test_runner.py: a run with a bogus zone name must produce a report with
failed=True and a non-zero CLI exit, and must not silently write an empty trace.
```

---

## P1 findings  [ALL FIXED]

Resolved in one pass. `ecoloop/config.py` now holds every tunable and `safety`, `metrics`,
`mcp_server` and `runner` import from it; the duplicated comfort-band literals are gone and
`COMFORT_TEMP_MIN_C` / `COMFORT_TEMP_MAX_C` are read rather than decorative. `action_source`
is set on the shared state by whoever starts the run and restored on reset. `energy_delta` and
`comfort_delta` are backfilled by `db.backfill_deltas(run_id, baseline_run_id)` against the
baseline at the same simulated time, with the definitions written into the docstring, since a
delta without a stated definition is just a number. The 900-second literal is replaced by a
timestep derived from the trace. Zone exclusion is documented as comfort-only because HVAC
electricity is metered plant-wide and cannot honestly be attributed per zone. `hardcoded` mode
proposes inside its own envelope, which moved its measured result from -0.17% to -0.35% facility
now that its values are no longer being silently clamped.

`PHASE0_ZONE` was removed from `.env`: the CLI stopped passing it when the runner went
five-zone, and an env var nothing reads is worse than no env var.

Guarded by `tests/test_config_and_audit.py`, which needs no EnergyPlus.

### Original findings

### 5. The comfort band lives in three places and the env vars are dead

`.env` and `.env.example` define `COMFORT_TEMP_MIN_C` and `COMFORT_TEMP_MAX_C`. A search across
`ecoloop/` finds no reader. Meanwhile the band is hardcoded as `21.0` and `25.0` in
`metrics.py`, and again as literals in the `get_state` payload in `mcp_server.py`. Editing
`.env` changes nothing, and editing one literal silently desynchronises the model's stated
bounds from the scoring.

### 6. `action_source` is always `llm`

```python
action_source=state.get_snapshot().get("action_source", "llm"),
```

The snapshot never contains an `action_source` key, so the default always wins. FR-5 requires
distinguishing `watchdog_fallback` rows, and FR-2's degradation path requires distinguishing
`fallback` rows. Neither can be recorded today.

### 7. `energy_delta` and `comfort_delta` are never written

Both columns exist per `spec.md` and stay NULL. FR-3 names them explicitly.

### 8. Peak demand assumes a 900-second timestep

```python
peak_kw = max(r["facility_electricity_j"] / 900.0 / 1000.0 ...)
```

Correct only while `Timestep,4` holds. It should derive seconds-per-timestep from the data or be
recorded in the run report.

### 9. Zone exclusion changes comfort but not energy

`summarize(exclude_zones=...)` filters the comfort calculation and leaves energy untouched,
because the facility meter is building-wide. FR-5 requires excluding a watchdog-failed zone from
the AI savings claim, and that is not currently possible with a facility-level number. The
honest options are a per-zone energy proxy or an explicit statement that exclusion applies to
comfort scoring only.

### 10. `hardcoded` mode proposes a value above the ceiling

It returns 26.0, and `COOL_MAX_C` is 25.0, so every proposal is clamped. The mode no longer
reproduces the Phase 0 control law its docstring describes, which is why its measured result
changed between phases.

### Combined investigation prompt for P1

```
Audit configuration and audit-trail completeness across ecoloop/.

1. Find every hardcoded comfort or setpoint constant. Confirm which .env variables are read by
   nobody (COMFORT_TEMP_MIN_C and COMFORT_TEMP_MAX_C are known dead) and which constants are
   duplicated (comfort band appears in metrics.py and mcp_server.py).
2. Trace action_source from the tool call to the database and confirm it is always 'llm'.
   Determine what the caller actually knows at that point, and where the true source should come
   from: the runner's mode, an explicit tool argument, or a field on the shared state.
3. Determine what energy_delta and comfort_delta should mean. They cannot be known at decision
   time, so decide whether they are backfilled at end of run by joining actions to timeseries on
   (run_id, zone, timestamp), and whether the delta is against the previous timestep or against
   the baseline run at the same sim_time. State the definition before implementing it.
4. Check every unit conversion for hardcoded timestep assumptions. metrics.py divides by 900.0.
5. For FR-5: determine whether per-zone energy attribution is possible from the meters available
   (Electricity:Zone:SPACE1-1 exists but covers only lights and equipment, not HVAC). If HVAC
   cannot be attributed per zone, say so, and define what zone exclusion can honestly mean.

Produce a written recommendation for each before changing code.
```

### Combined fix prompt for P1

```
Centralise configuration and complete the audit trail.

1. Create ecoloop/config.py holding every tunable read once from the environment: comfort band,
   setpoint envelope, deadband, cadence, database path, zone list. safety.py, metrics.py and
   mcp_server.py must all import from it. Delete the duplicate literals. Any .env variable that
   nothing reads must either be wired up or removed from .env.example, not left as decoration.
2. Make action_source real. Pass it explicitly from the caller that knows it, defaulting to the
   runner's mode. Values: llm, scripted, fallback, watchdog_fallback, write_time_clamp.
3. Backfill energy_delta and comfort_delta at end of run, in db or metrics, using the definition
   agreed in the investigation step. Document the definition in the column comment.
4. Derive seconds-per-timestep from num_time_steps_in_hour and record it in the run report.
   Remove the 900.0 literal from metrics.py.
5. Fix `hardcoded` mode to propose values inside the envelope, or state in its docstring that it
   is intentionally out of range to exercise the clamp. Pick one and make the code match.

All existing tests must still pass, and the baseline result must be unchanged at 920.23 kWh.
Any movement in that number means a refactor changed behaviour and must be investigated.
```

---

## P2: Phase 3 robustness, listed so it is not rediscovered

The agent has no timeout. `SyncMCPClient.call` passes a timeout to `future.result()`, but a
timeout there abandons a coroutine that keeps running against a session whose state is then
unknown. `_control` catches agent exceptions and leaves the previously staged setpoints in force
forever, with no consecutive-failure counting and no call to `safety.safe_default()`, which
exists and is tested but is never invoked by production code.

`SyncMCPClient.call` dereferences `self._session` without checking that `connect()` succeeded,
and there is no reconnect path, so a single transport blip ends the run's agency silently while
the simulation continues with stale setpoints.

Smaller items: `db.connect(path)` ignores its argument after the first call because the
connection is a module global; `metrics.compare` divides by `baseline["total_kwh"]` with no zero
guard while the HVAC equivalent is guarded; `write_clamps` counts timesteps rather than distinct
clamp events, which is why it read 5 instead of something proportional to occupied hours;
`ControlLoop.ticks` is created with `getattr` at call time rather than initialised in
`__init__`.

### Fix prompt for P2

```
Implement the Phase 3 degradation path in ecoloop/agent.py and ecoloop/mcp_client.py, per FR-2
and the 30%-weighted robustness criterion.

1. Wrap every agent invocation in one place with a hard timeout of 2x the measured median
   latency. On timeout, exception, malformed output, or a missing reason: log the failure, apply
   safety.safe_default() for every zone, tag those actions action_source='fallback', and let the
   simulation continue. safe_default() is written and tested but currently unreachable from
   production code; that must change.
2. Count consecutive failures. After three, switch the run to rule-based control for the
   remainder, log a single loud event, and record it in the run report so the dashboard can show
   it. A completed degraded run is worth more than a crashed clever one.
3. In SyncMCPClient: raise a clear error if call() is used before connect(); on a timeout,
   cancel the underlying coroutine and mark the session unhealthy; add one reconnect attempt
   before declaring the agent dead.
4. Clean up: make db.connect(path) either honour the argument or drop it; guard the division in
   metrics.compare; make write_clamps count distinct clamp events with an explanatory name;
   initialise ControlLoop.ticks in __init__.

Test in a new tests/test_degradation.py, with no EnergyPlus required for the first three cases:
monkeypatch the agent call to raise, to hang past the timeout, to return "{{{", and to return a
tool call with a blank reason. Assert in each case that a valid setpoint is still produced, that
it is tagged fallback, and that the loop continues. Then assert that four consecutive failures
flips the run to rule-based for the remainder.
```

---

## Suggested order

Fix P0-1 first and alone. It changes measured energy, so every number in `README.md` and
`docs/architecture.md` needs regenerating afterwards, and doing that once is better than twice.
P0-2 and P0-4 are small and independent. P0-3 is best done after P0-1, since the applied-value
recording should capture the corrected write path rather than the latching one.

P1 is a single refactor pass with one hard invariant: the baseline must still report 920.23 kWh.
Any movement means behaviour changed during what was supposed to be a consolidation.

P2 is Phase 3 proper and should be built alongside the agent rather than before it.
