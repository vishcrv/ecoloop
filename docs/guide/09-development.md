# 9. Development

## Test suites

No test framework. Each file is a standalone script of asserts with a `__main__` block, run
directly. This is deliberate: the suites that matter most need EnergyPlus or a live MCP server,
and fixture machinery around that is more code to get wrong than the tests themselves.

```powershell
.venv\Scripts\python.exe tests\test_safety.py            # no deps
.venv\Scripts\python.exe tests\test_config_and_audit.py  # no deps
.venv\Scripts\python.exe tests\test_degradation.py       # needs a free port
.venv\Scripts\python.exe tests\test_mcp_roundtrip.py     # needs EnergyPlus
.venv\Scripts\python.exe tests\test_runner.py            # needs EnergyPlus, slowest
```

None require an API key. `test_degradation.py` monkeypatches the provider.

### What each one guards

**`test_safety.py`** proves no input produces an out-of-envelope output. In-range passthrough,
out-of-range clamping, malformed input (`None`, `"twenty"`, `""`, `[]`, `{}`, `NaN`, `±inf`),
deadband enforcement, the one-sided-proposal regression, and a 169-pair property check.

**`test_config_and_audit.py`** guards things that were silently wrong once. That `.env` actually
drives config, that the comfort band has one definition rather than three, that `action_source`
is real rather than a lookup on a key nobody wrote, that the deltas are backfilled, and that
`hardcoded` mode proposes inside its own envelope rather than being silently clamped.

**`test_degradation.py`** is 15 checks over the failure path: provider raising, hanging past the
timeout, returning prose with no call, returning a blank reason, oscillating. Also the Gemini
schema sanitizer, the retry-delay parsing for all three provider dialects, and the two prompt
properties that the first live run got wrong.

**`test_mcp_roundtrip.py`** drives a full 7-day run through real MCP tool calls with a scripted
controller and no LLM, so transport and model nondeterminism are never debugged at the same
time.

**`test_runner.py`** is the EnergyPlus suite: the sim clock including day rollover, that
baseline never actuates, energy reconciliation to 0.09%, that facility energy is not multiplied
by zone count, timezone-independent cadence, loud failure on bad handles, and the actuator
latch regression.

### The invariant

`test_runner.py` asserts the baseline is 920.23 kWh. That figure has held through every
refactor. If a change moves it, the change altered the comparison the entire savings claim
rests on, and that is the first thing to investigate.

---

## Adding an LLM provider

Providers are three functions in `agent.py`, not a class hierarchy, because only the request
shape differs. To add one:

1. Write `call_yourprovider(system, user, tools, model, key, timeout) -> dict` returning
   `{"text": str, "tool_calls": [{"name": ..., "args": {...}}]}`.
2. Use `_post_retrying` rather than `httpx.post` directly, so rate limits are handled.
3. If the provider states its retry delay in a new way, extend `_retry_delay`. It currently
   reads a `retry-after` header, Gemini's structured `RetryInfo`, and Groq's prose.
4. Add a branch in `Agent._invoke`.
5. If the provider rejects JSON Schema keywords, reuse or extend `sanitize_schema`.

Tool schemas always come from the MCP server's `list_tools()`. Do not hand-write a second copy.

---

## Changing the prompt

The prompt is the highest-leverage and least-guarded surface in the system. Two properties are
asserted by tests, and you should add to them rather than remove them:

- `test_prompt_states_which_direction_saves_energy` requires the direction sentences to be
  present. Their absence caused the worst control failure this project had.
- `test_previous_setpoint_is_shown_to_the_model` requires the `you_set` column, which is what
  makes the no-reversal rule checkable by the model.

Before spending a full run's tokens, probe on scenarios with known-correct answers: occupied and
comfortable on a hot afternoon, empty at 02:00, occupied and genuinely too warm, unchanged since
the last decision, and empty an hour before arrivals. That five-case probe cost about 8K tokens
and caught the direction error that a full run would have cost 200K to discover.

Remember the payload is sent once per decision. Additions are a recurring cost against a
per-minute token ceiling, not a one-off.

---

## Modifying the write path

Preserve one property: **every actuator is put into an explicit state on every timestep**,
either overridden with a validated value or released with `reset_actuator`. There is no third
state, because these actuators latch and a single unreleased write persists for the rest of the
run.

Also preserve the two-clamp arrangement. The decision-time clamp teaches the model; the
write-time clamp is what prevents a fatal error from a schedule change the controller did not
make.

---

## Threading rules

- Every EnergyPlus API call happens on the EnergyPlus thread. The MCP tool stages values; it
  never actuates.
- The callback must not hold the state lock while invoking the agent, or the agent's own tool
  calls deadlock against it.
- Nothing may raise out of `on_timestep`. It is wrapped, and it must stay wrapped: an exception
  there kills the run.

---

## Repository layout

```
ecoloop/          the system
  runner.py       EnergyPlus callback, handles, write path
  agent.py        providers, prompt, degradation
  mcp_server.py   tools, decision-time clamp, audit
  mcp_client.py   sync wrapper over the async SDK
  safety.py       the validator, pure
  state.py        thread bridge
  db.py           schema and writes
  metrics.py      summarise and compare
  config.py       every tunable
  dashboard.py    self-contained HTML report
  replay.py       re-render a finished run
tests/            five standalone suites
models/           base.idf, weather.epw
docs/guide/       this documentation set
docs/project/     problem statement, requirements, phase record, hardening log, demo script
runs/             run output; two runs are committed as evidence
main.py           CLI entry point
```

---

## Conventions

- Comments explain **why**, especially where the code looks odd because reality is odd. Several
  of the strangest lines exist because of specific EnergyPlus behaviour, and removing them
  reintroduces bugs that cost hours.
- Constants live in `config.py`. Do not re-declare one at its point of use.
- Non-trivial logic leaves one runnable check behind.
- Commit at every verified working state. Commit messages state what was wrong and how it was
  found, not just what changed.

---

## Not built

| Feature | Status |
|---|---|
| FR-4 carbon and peak-price signals | Not built. Load shifting is judged on energy alone. |
| FR-5 sensor watchdog | Not built. `anomalies` table and `watchdog_fallback` source reserved. |
| FR-6 EnergyPlus self-correction | Not built. `eplus_errors` table and `proposed_fix` reserved. |
| Multi-agent arbitration | Out of scope. |
| Reflective memory / RAG | Out of scope. |
