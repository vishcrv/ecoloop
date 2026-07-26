# 8. Troubleshooting

Every entry here is a failure that actually occurred during development, with the symptom you
would see and what it really meant.

---

## Setup

### `missing required env var: EPLUS_INSTALL_PATH` when it is clearly in `.env`

The file has a byte order mark. PowerShell's `Set-Content -Encoding utf8` writes one, and the
first variable in the file then parses as `\ufeffEPLUS_INSTALL_PATH`.

```powershell
.venv\Scripts\python.exe -c "from dotenv import dotenv_values; print(list(dotenv_values('.env'))[:3])"
```

If the first key has a strange prefix, rewrite without a BOM:

```powershell
$t = [IO.File]::ReadAllText("$PWD\.env") -replace [char]0xFEFF, ''
[IO.File]::WriteAllText("$PWD\.env", $t, (New-Object Text.UTF8Encoding $false))
```

### `ModuleNotFoundError: No module named 'pyenergyplus'`

`pyenergyplus` ships inside the EnergyPlus installation, not on PyPI. `EPLUS_INSTALL_PATH` must
point at the directory that *contains* the `pyenergyplus` folder, not at the folder itself.
`pip install pyenergyplus` installs an unrelated package and will not help.

### `dotenv` finds nothing when running a script from another directory

`load_dotenv()` resolves relative to the calling file, not the working directory. Pass an
explicit path: `load_dotenv(r"C:\path\to\project\.env")`.

---

## Runs

### The run exits 0 but `logged_timesteps` is 0

A run that logs nothing is treated as failed and exits non-zero, so if you see this on an older
build, update. The usual cause is handle resolution: zone or schedule names in `.env` do not
match the IDF. Look for:

```
[fatal] handles never resolved (check IDF zone/schedule names): [...]
```

The list names exactly which handles failed. Check `ZONES`, `COOL_SETPOINT_SCHEDULE` and
`HEAT_SETPOINT_SCHEDULE` against the IDF.

### `DualSetPointWithDeadBand: Effective heating set-point higher than effective cooling`

EnergyPlus terminates when the heating setpoint exceeds the cooling setpoint. This is what the
write-time clamp exists to prevent, so seeing it means the clamp was bypassed or its bounds are
misconfigured.

Check that `SETPOINT_COOL_MIN_C` is at least `COMFORT_TEMP_MIN_C + MIN_DEADBAND_C`. At the
defaults that is 21.0 + 1.5 = 22.5. A lower cooling floor lets the deadband guard push heating
below the comfort floor.

### Zone temperatures stuck at an odd value all night, for days

The actuator latch. `Zone Temperature Control` actuators hold a written value until
`reset_actuator` is called. A single write persists for the rest of the run.

The current write path puts every actuator into an explicit state on every timestep, either
overridden or released, so this should not recur. If you are modifying `runner.py`, preserve
that property. `test_actuators_are_released_not_latched` guards it.

### Energy looks about half of what it should

Reading output *variables* instead of *meters*. Variables report per HVAC sub-timestep; meters
accumulate over the zone timestep. Use `get_meter_value`.

### `Electricity:Facility` meter handle is -1

It does not resolve in EnergyPlus 26.1.0 while all other meters do. Meter handles are 0-based
list indices and Facility is index 0, colliding with the API's not-found sentinel. Sum
`Electricity:Building`, `Electricity:HVAC` and `Electricity:Plant` instead, which
`eplusout.mtd` confirms is equivalent.

### Timestamps like `09:65`

`ex.minutes()` reports the HVAC system sub-timestep, which varies with convergence. Derive
minutes from `zone_time_step_number()` instead.

### One extra decision per simulated day

The final timestep of a day is hour 24, and EnergyPlus still reports the previous date for it.
Formatting `hour % 24` by hand labels midnight of the next day as 00:00 of the day that ended,
which puts the row out of order and looks like a fresh decision window. Let `timedelta` carry
the rollover.

---

## The LLM

### `CERTIFICATE_VERIFY_FAILED` on every provider call

A TLS-inspecting proxy. The chain validates against the OS certificate store but not against
certifi's bundle. `truststore` is in `requirements.txt` and injected at import in `agent.py`;
confirm it is installed.

### 429 immediately, `limit: 0` or a very low limit

The daily quota for that model is exhausted, or the model has no free-tier allocation on your
key. Quotas are **per model**, so switching models gives a fresh budget. Check what a key can
actually reach:

```powershell
.venv\Scripts\python.exe -c "import os,httpx,truststore;truststore.inject_into_ssl();from dotenv import load_dotenv;load_dotenv();print([m['id'] for m in httpx.get('https://api.groq.com/openai/v1/models',headers={'Authorization':'Bearer '+os.environ['LLM_API_KEY']},timeout=30).json()['data']])"
```

### The run degrades to rule-based partway through

Check `run_report.json` for `degraded_to_rule_based: true` and the log for `[agent failure]`.
Two common causes:

**Quota exhausted mid-run.** Read [the token budget table](03-configuration.md#token-budget-and-cadence)
and pick a cadence that fits. A 7-day hourly run costs about 299K tokens, which no free tier
covers with a capable model.

**Pacing too aggressive.** `LLM_MIN_INTERVAL_S=0` against a per-minute token limit produces
repeated 429s. Set it from the limit: Groq free tier allows 12000 tokens per minute against
~1770 per decision, so 9 seconds is safe.

### `no tool call and no explanation`

The model returned an empty candidate. On Gemini this is usually `MAX_TOKENS`: thinking tokens
count against `maxOutputTokens`, and a measured decision spends around 550 of them before
writing anything. The budget is 4096 for this reason. The error message now names the
`finishReason`, which distinguishes this from `SAFETY` and `RECITATION`.

### Every setpoint rejected with "provide at least one of cooling or heating"

The model is expressing "no change" by calling the tool with both values null. This is handled:
such calls are dropped client-side and counted as a deliberate hold rather than a failure. If
you see it as a *failure* in the log, the build predates that fix.

### The model proposes setpoints that get clamped constantly

The prompt is not conveying the envelope. Check that `setpoint_bounds()` appears in the payload
and that `SETPOINT_COOL_MIN_C`/`MAX_C` are sane. A model that is told the bounds generally
respects them: the submission run had zero clamps across 85 decisions.

### The model lowers cooling setpoints "to save energy"

It has the physics backwards, which is a prompt failure rather than a model failure. The system
prompt must state the direction explicitly and first.
`test_prompt_states_which_direction_saves_energy` asserts those sentences are present.

---

## Reporting and demo

### `sqlite3` is not recognised

There is no SQLite CLI on a stock Windows box. Use `main.py actions <run_id>`.

### Ctrl+C prints a traceback

Fixed: the entry point handles `KeyboardInterrupt`, prints `stopped.` and exits 130.

### Latency reported as ~13 s for a model that answers in ~1 s

Older builds included the deliberate rate-limit sleep in the measured latency. Current builds
subtract it and report `rate_limit_wait_s` separately.

### The dashboard shows nothing, or five times the real energy

`facility_electricity_j` is a building-wide value repeated on every zone's row. It must be
summed over one zone. If you are modifying `metrics.py` or `dashboard.py`,
`test_facility_energy_not_multiplied_by_zone_count` guards this.

---

## When nothing else fits

The baseline is a fixed reference point. If `main.py metrics runs/baseline` does not report
920.23 kWh with an unmodified model and weather file, something changed that should not have,
and that is a better lead than anything downstream.
