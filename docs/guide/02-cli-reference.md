# 2. CLI reference

Every command lives behind `main.py`. All examples assume `.venv\Scripts\python.exe` on
Windows; substitute `.venv/bin/python` elsewhere.

```
main.py run        run a simulation
main.py metrics    summarise a run, optionally against a baseline
main.py dashboard  write the savings dashboard as one HTML file
main.py actions    print a run's decision log
main.py replay     replay a finished run's decision loop, slowly
main.py backfill   fill energy_delta and comfort_delta on an AI run
```

---

## `run`

Runs EnergyPlus with the control loop attached.

```
main.py run --mode {baseline|hardcoded|ai} [--out DIR] [--cadence MINUTES]
```

| Option | Default | Meaning |
|---|---|---|
| `--mode` | `baseline` | Which controller drives the building |
| `--out` | `runs/<mode>_<timestamp>` | Output directory for EnergyPlus files and `trace.csv` |
| `--cadence` | `LLM_CADENCE_MINUTES` (60) | Simulated minutes between LLM decisions. `ai` mode only. |

### Modes

**`baseline`** reads and logs but never writes an actuator. EnergyPlus's own schedules run the
building. This is the comparison every savings claim is made against, and the mode is
deliberately incapable of writing: the difference from `ai` mode is a single line that returns
no controls. A test asserts that a baseline run produces setpoints identical to the schedule.

**`hardcoded`** applies a fixed bang-bang rule through the full write path. Use it to prove
actuation works without spending API tokens.

**`ai`** starts the MCP server, connects a client, builds the agent, and lets the model decide
on the supervisory cadence. Requires provider configuration.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Run completed and logged data |
| 1 | Run failed. A run that logs zero timesteps is a failure regardless of what EnergyPlus reported. |
| 130 | Interrupted with Ctrl+C |

### Example

```powershell
.venv\Scripts\python.exe main.py run --mode ai --cadence 120 --out runs/ai_7day
```

The report is printed and also written to `<out>/run_report.json`. Fields worth watching:

| Field | Healthy value |
|---|---|
| `logged_timesteps` | 672 for a 7-day run at 15-minute timesteps |
| `failed` | `false` |
| `agent_failures` | 0 |
| `degraded_to_rule_based` | `false` |
| `write_time_clamp_events` | 0 means the model stayed inside the envelope unaided |
| `setpoint_reversals` | 0 means it never contradicted its own previous decision |
| `llm_median_s` | Model latency, net of deliberate rate-limit waiting |
| `rate_limit_wait_s` | How long was spent waiting on quota, reported separately |

---

## `metrics`

```
main.py metrics RUN_DIR [--against BASELINE_DIR]
```

Prints a JSON summary. With `--against` it adds a comparison block containing the percentage
reductions.

```powershell
.venv\Scripts\python.exe main.py metrics runs/ai_7day --against runs/baseline
```

Two energy figures are always reported and you should quote both. `total_kwh` is the whole
building including lights and plug loads, which are schedule-driven and identical in both runs,
so they dilute the percentage. `hvac_kwh` is the share this controller can actually move.
Quoting only the second overstates the achievement; quoting only the first hides it.

Comfort is scored during occupied timesteps only. An empty zone has no comfort requirement, and
counting it would reward the controller for cooling an empty room.

---

## `dashboard`

```
main.py dashboard RUN_DIR --against BASELINE_DIR [--run-id N] [--out FILE]
```

Writes one self-contained HTML file with inline SVG and no scripts or external requests. It
opens from disk and can be committed as evidence.

```powershell
.venv\Scripts\python.exe main.py dashboard runs/ai_7day --against runs/baseline
start runs\ai_7day\dashboard.html
```

`--run-id` selects which run's decisions appear in the log table. If omitted it is read from
`<run_dir>/run_report.json`. Default output is `<run_dir>/dashboard.html`.

---

## `actions`

```
main.py actions RUN_ID [--limit N] [--source llm|fallback|all]
```

Prints the audit trail: what the model asked for, what the building received, whether the
validator changed it, and why.

```powershell
.venv\Scripts\python.exe main.py actions 14 --limit 8
```

```
sim time     zone        asked  applied  clamp  reason
--------------------------------------------------------------------------------
07-01 00:15  SPACE1-1     25.0     25.0     no  SPACE1-1 unoccupied, temperature 20.7C below...
07-01 02:00  SPACE2-1     25.0     25.0     no  No occupants; zone temperature 20.5C is below...
```

`--source fallback` shows only decisions made by the degradation path rather than by the model,
which is how you tell a healthy run from one that was quietly running on safe defaults.

---

## `replay`

```
main.py replay RUN_ID [--baseline-run-id N] [--speed SECONDS] [--cadence MIN] [--limit N]
```

Replays a finished run's decision loop from the audit trail at a readable pace. Makes no API
calls and needs no quota. Every value shown was recorded during the live run, and the payload
is rendered through the same function the live loop uses, so the format is identical.

```powershell
.venv\Scripts\python.exe main.py replay 14 --baseline-run-id 7 --speed 2 --limit 6
```

| Option | Default | Meaning |
|---|---|---|
| `--baseline-run-id` | none | Run whose observed setpoints give the schedule's own intent. A baseline run never actuates, so its setpoints are the schedule. |
| `--speed` | 2.5 | Seconds between blocks. Six decisions at `--speed 2` takes 34 seconds. |
| `--limit` | all | Stop after N decision points |

Every block is headed `REPLAY`, and the summary states that no API calls were made. This is
intentional: the tool exists to show a real run again, not to present a recording as live.

---

## `backfill`

```
main.py backfill RUN_ID BASELINE_RUN_ID
```

Fills `energy_delta` and `comfort_delta` on an AI run's action rows. Neither can be known when
a decision is made, so they are computed afterwards against the baseline at the same simulated
time.

```powershell
.venv\Scripts\python.exe main.py backfill 14 7
```

`energy_delta` is HVAC kWh over the hour following the action minus the baseline's. It is a
whole-building figure repeated on each zone's row, because HVAC electricity is metered at the
plant and cannot honestly be attributed to one zone. `comfort_delta` is degree-hours outside
the band for that zone, which is genuinely per zone.

---

## Environment overrides

Two variables change CLI behaviour rather than system behaviour:

```powershell
$env:ECOLOOP_VERBOSE='1'   # print the full loop: payload, tool calls, actuator writes
$env:SQLITE_DB_PATH='./scratch.db'   # keep a run out of the main audit database
```
