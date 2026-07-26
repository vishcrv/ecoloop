# 3. Configuration

Everything is read from the environment, loaded from `.env` at startup. There is one place that
reads it, `ecoloop/config.py`, and nothing re-declares a constant at its point of use. A test
enforces that: `test_env_actually_drives_config` reloads the module with an override and
asserts the value moves through to the comfort band and the setpoint envelope.

This matters because it was once wrong. `COMFORT_TEMP_MIN_C` and `COMFORT_TEMP_MAX_C` existed
in `.env` and nothing read them, while the band was hardcoded in two other places. Editing the
config file changed nothing.

---

## Required

| Variable | Example | Notes |
|---|---|---|
| `EPLUS_INSTALL_PATH` | `C:\EnergyPlus\EnergyPlus-26.1.0-...` | Directory containing `pyenergyplus/`. Not a pip package. |
| `IDF_PATH` | `models/base.idf` | Building model |
| `WEATHER_FILE_PATH` | `models/weather.epw` | Weather file |

Missing any of these fails immediately with a named error rather than partway through a run.

---

## Building model

| Variable | Default | Notes |
|---|---|---|
| `ZONES` | `SPACE1-1,...,SPACE5-1` | Comma-separated zones under control |
| `COOL_SETPOINT_SCHEDULE` | `Clg-SetP-Sch` | Cooling thermostat schedule name in the IDF |
| `HEAT_SETPOINT_SCHEDULE` | `Htg-SetP-Sch` | Heating thermostat schedule name |

`PLENUM-1` is deliberately excluded from `ZONES`: it is unoccupied and carries its own
schedules.

The two schedule names are read through the `Schedule Value` output variable to recover what
the building *would* do with no controller attached. This is not the same as reading the zone
thermostat setpoint, which reflects our own writes. Clamping against a value we produced last
timestep makes the guard oscillate against itself, which is a bug this project shipped once.

If these names are wrong the run stops loudly at the first opportunity and names the handles it
could not resolve.

---

## Comfort and safety bounds

Two distinct concepts, easy to confuse.

**The comfort band** is on zone air temperature and is what the controller is scored against.

| Variable | Default | Notes |
|---|---|---|
| `COMFORT_TEMP_MIN_C` | 21.0 | Scored during occupied timesteps only |
| `COMFORT_TEMP_MAX_C` | 25.0 | |

The defaults derive from the baseline's own occupied range, 22.2 to 23.9 C, so the baseline
passes with zero violations and any AI violation is caused rather than inherited.

**The setpoint envelope** bounds what may be written to the thermostat.

| Variable | Default | Notes |
|---|---|---|
| `SETPOINT_COOL_MIN_C` | 22.5 | See the warning below before lowering this |
| `SETPOINT_COOL_MAX_C` | 25.0 | |
| `SETPOINT_HEAT_MIN_C` | 20.0 | |
| `SETPOINT_HEAT_MAX_C` | 23.0 | |
| `MIN_DEADBAND_C` | 1.5 | Minimum gap between heating and cooling |

> **Do not lower `SETPOINT_COOL_MIN_C` below `COMFORT_TEMP_MIN_C + MIN_DEADBAND_C`.**
> Enforcing the deadband can push heating down to `cooling - deadband`. At the defaults,
> 22.5 - 1.5 = 21.0, exactly the comfort floor. A lower cooling bound lets the safety guard
> push heating below the band it exists to protect.

**Fallback setpoints**, applied when the agent fails entirely:

| Variable | Default | Notes |
|---|---|---|
| `SAFE_COOL_C` | 23.9 | The baseline schedule's own occupied cooling value |
| `SAFE_HEAT_C` | 22.2 | The baseline schedule's own occupied heating value |

These are the baseline values on purpose, so a total agent failure degrades to precisely the
behaviour being benchmarked against rather than to something new and unvalidated.

---

## LLM provider

| Variable | Default | Notes |
|---|---|---|
| `LLM_PROVIDER` | `gemini` | `openai`, `gemini` or `ollama` |
| `LLM_MODEL` | `gemini-2.0-flash` | Model identifier |
| `LLM_API_KEY` | none | Required for `openai` and `gemini` |
| `LLM_BASE_URL` | `https://api.groq.com/openai/v1` | Used by `openai` only |
| `OLLAMA_HOST` | `http://localhost:11434` | Used by `ollama` only |
| `LLM_TIMEOUT_S` | 30 | Bounds connect and read on every provider call |
| `LLM_MIN_INTERVAL_S` | 13 | Minimum seconds between requests |
| `LLM_CADENCE_MINUTES` | 60 | Simulated minutes between decisions |

`LLM_PROVIDER=openai` means "any OpenAI-compatible endpoint". Groq, Together, OpenRouter and a
local vLLM are all reached this way, distinguished only by `LLM_BASE_URL`.

### Recommended: Groq with an open-source model

```ini
LLM_PROVIDER=openai
LLM_MODEL=llama-3.3-70b-versatile
LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_API_KEY=gsk_...
LLM_MIN_INTERVAL_S=9
```

### Fully local, no network

```ini
LLM_PROVIDER=ollama
LLM_MODEL=qwen2.5:14b
OLLAMA_HOST=http://localhost:11434
LLM_MIN_INTERVAL_S=0
```

### Gemini

```ini
LLM_PROVIDER=gemini
LLM_MODEL=gemini-flash-latest
LLM_API_KEY=...
LLM_MIN_INTERVAL_S=13
```

Gemini works but has two practical problems. Its free tier allows 20 requests per day, which
cannot cover a run, and it is proprietary, which does not satisfy the open-source requirement
this project was built against. It also needs schema conversion that the other providers do
not, described in [Architecture](04-architecture.md#provider-layer).

---

## Token budget and cadence

**This is the setting most likely to ruin a run, so it gets its own section.**

A decision costs about 1770 tokens measured: 1509 prompt plus roughly 260 completion. The
prompt is dominated by the system prompt and the tool schemas, both of which are resent every
call, so the cost is essentially fixed per decision rather than growing with run length.

Decisions per 7-day run:

| Cadence | Decisions | Tokens |
|---|---|---|
| 60 min | 169 | ~299K |
| 90 min | 113 | ~200K |
| 120 min | 85 | ~150K |
| 240 min | 43 | ~76K |

Against Groq free-tier daily caps:

| Model | Tokens/day | Decisions affordable | Hourly 7-day run fits? |
|---|---|---|---|
| `llama-3.3-70b-versatile` | 100K | ~56 | No |
| `openai/gpt-oss-120b` | 200K | ~113 | No |
| `openai/gpt-oss-20b` | 200K | ~113 | No |
| `qwen/qwen3.6-27b` | 200K | ~113 | No |
| `llama-3.1-8b-instant` | 500K | ~280 | Yes, but an 8B model reasons noticeably worse |

**Hourly cadence over seven days is not reachable on a free tier with a capable model.** The
published results use a 2-hour cadence on `openai/gpt-oss-120b`, which fits inside 200K with
margin. This is a quota constraint, not a design preference.

Quotas are metered per model, so switching models gives you a fresh daily budget.

`LLM_MIN_INTERVAL_S` should be set from the per-minute limit rather than the daily one. Groq
free tier allows 12000 tokens per minute against ~1770 per decision, which is about 7 decisions
a minute, so 9 seconds is a safe floor. Setting it to 0 will produce rate-limit errors; the
retry logic recovers, but you burn wall clock on avoidable retries.

---

## Storage and diagnostics

| Variable | Default | Notes |
|---|---|---|
| `SQLITE_DB_PATH` | `./ecoloop.db` | Audit database. Point at a scratch file to keep experiments out of it. |
| `MCP_PORT` | 8765 | MCP server port |
| `ECOLOOP_VERBOSE` | off | `1` prints the payload sent, tool calls received, and every actuator write |

`ECOLOOP_VERBOSE=1` produces about 25 lines per decision. It is off by default and on it is the
only view of the loop that a demonstration can point at.

---

## A note on `.env` encoding

Write `.env` as UTF-8 **without a byte order mark**. PowerShell's `Set-Content -Encoding utf8`
adds one, which makes the first variable in the file parse as `\ufeffEPLUS_INSTALL_PATH` and
appear missing. If a variable you can plainly see is reported as unset, this is why. Verify
with:

```powershell
.venv\Scripts\python.exe -c "from dotenv import dotenv_values; print(list(dotenv_values('.env'))[:3])"
```
