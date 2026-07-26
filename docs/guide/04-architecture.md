# 4. Architecture

## The shape of the problem

Existing MCP servers for EnergyPlus operate before or after a run: edit an IDF, run it, parse
the output. Eco-Loop operates *during* one. The simulation is paused, mid-run, while a language
model decides what to do, and the decision lands in the same running simulation.

That constraint dictates almost every design choice below.

## Component map

```mermaid
flowchart TB
    subgraph proc["one Python process"]
        subgraph ep["EnergyPlus thread (owns the sim)"]
            EP["EnergyPlus 26.1.0"]
            CB["ControlLoop.on_timestep<br/>runner.py"]
            EP -->|"end of zone timestep,<br/>clock stopped"| CB
            CB -->|"set_actuator_value /<br/>reset_actuator"| EP
        end

        ST[("shared state<br/>state.py<br/>one RLock")]

        subgraph mcpt["MCP server thread"]
            MCP["FastMCP<br/>get_state / set_setpoint"]
            SAFE["safety.clamp<br/>deterministic validator"]
            MCP --> SAFE
        end

        AG["Agent<br/>agent.py"]
        DB[("SQLite<br/>db.py")]
    end

    LLM["LLM provider<br/>Groq / Gemini / Ollama"]

    CB -->|"publish snapshot"| ST
    ST -->|"read snapshot"| MCP
    SAFE -->|"stage setpoint"| ST
    ST -->|"pending setpoints"| CB
    CB -->|"invoke on cadence"| AG
    AG <-->|"HTTPS, tool calls"| LLM
    AG -->|"MCP over streamable-HTTP"| MCP
    MCP --> DB
    CB --> DB
```

Everything is one process. The MCP server is not a separate service; it runs in a daemon thread
so the transport, the tool schemas and the audit path are all real, while deployment stays a
single command.

## One decision cycle

```mermaid
sequenceDiagram
    participant EP as EnergyPlus
    participant CB as ControlLoop
    participant S as shared state
    participant A as Agent
    participant L as LLM
    participant T as set_setpoint tool
    participant V as safety.clamp

    EP->>CB: end of zone timestep (clock stopped)
    CB->>CB: read 4 vars x 5 zones, 3 meters, 2 schedules
    CB->>S: publish snapshot
    Note over CB: lock released before the agent is called
    CB->>A: decide(snapshot) if cadence is due
    A->>L: system prompt + state table + tool schemas
    L-->>A: tool calls, each with a required reason
    A->>T: set_setpoint(zone, cooling, heating, reason)
    T->>V: clamp against live setpoints
    V-->>T: final pair + was_clamped + note
    T->>S: stage setpoint
    T-->>A: result, including whether it was clamped
    A-->>CB: return
    CB->>S: read pending
    CB->>V: clamp again, against the schedule's own intent
    CB->>EP: set_actuator_value, or reset_actuator to release
    Note over CB,EP: every actuator is put in an explicit state every timestep
```

## Why the threading is arranged this way

EnergyPlus owns the main thread and calls back synchronously. The MCP tool handlers run on the
server thread and need the same live state. That is the entire reason `state.py` exists: one
module-level singleton behind one lock.

The locking discipline is short and load-bearing:

```
with lock: write snapshot          # brief
(no lock)  invoke agent            # tools acquire the lock themselves
with lock: read pending setpoints  # brief
(no lock)  write actuators         # EnergyPlus API, only ever from the EnergyPlus thread
```

The callback must never hold the lock while waiting on the agent, because the agent's own tool
calls would then deadlock against it.

Every EnergyPlus API call happens on exactly one thread. The MCP tool never touches the
simulation; it stages a value, and the EnergyPlus thread performs the write on its next
timestep.

## Supervisory cadence

The model decides every N simulated minutes. The deterministic controller applies the last
decision on all 672 timesteps.

This exists because the simulation is free and the model is not. A 7-day run simulates in 0.83
seconds with a median callback of 0.0016 ms. Adding a model call to every timestep would mean
672 calls; on the supervisory cadence it is 85. Setpoints persist between decisions, so a slow
model degrades control resolution rather than stalling the simulation clock.

Cadence bucketing is deliberately timezone-independent. An earlier version used
`dt.timestamp()`, which interprets a naive datetime as local time; on a host at UTC+05:30 the
hourly buckets broke at :30 past the hour and a policy written for 04:00 to 06:00 actually ran
04:30 to 06:30. The simulated clock is a simulated wall clock with no real timezone and must
never be routed through one.

## The write path

Every actuator is put into an explicit state on every timestep: either overridden with a
validated value, or released back to the IDF schedule with `reset_actuator`. There is no third
"whatever was written earlier" state.

This is not defensive coding. `Zone Temperature Control` actuators **latch**: a single write
persists for the rest of the run unless explicitly released. One deadband correction once held
the building at 21 C every night for six days because nothing released it. `reset_actuator`
costs about 2.6 microseconds and is a no-op if the actuator was never set.

Actuation is per zone via `Zone Temperature Control`. The `Schedule:Compact` route was tried
and rejected: all five zones share one `Clg-SetP-Sch`, so writing the schedule moves every zone
together and per-zone control becomes impossible.

## Provider layer

Three functions rather than a class hierarchy, because the only thing that differs is request
shape.

| `LLM_PROVIDER` | Reaches |
|---|---|
| `openai` | Groq, Together, OpenRouter, vLLM, anything OpenAI-compatible |
| `gemini` | Google Generative Language API |
| `ollama` | Local Ollama |

Tool schemas come from the MCP server's own `list_tools()` rather than being written a second
time. Two hand-maintained copies of one signature is how a tool silently stops matching.

**Gemini needs a schema sanitizer; the others do not.** FastMCP derives schemas from type hints,
so `float | None` arrives as `anyOf: [{type: number}, {type: null}]` carrying `title` and
`default`. Gemini's function declarations reject the unknown keys and cannot read the `anyOf`,
so optional arguments are collapsed to their non-null type and left out of `required`.
`sanitize_schema` does this recursively.

## Prompt design

The system prompt is about 500 tokens and states, in order:

1. **Which direction saves energy, before anything else.** Raising the cooling setpoint saves;
   lowering it costs; the only legitimate reason to lower is comfort. This is first because its
   absence caused the worst failure this project had: the model lowered setpoints to the
   minimum with the stated reason "to reduce energy consumption", which is backwards.
2. **Ranked priorities**, so there is a tie-break rule rather than a list of good things.
3. **How this building behaves**: occupancy comes from the payload and outranks the clock;
   pre-cooling one to three hours ahead is worthwhile, pre-cooling at 03:00 is waste.
4. **A no-reversal rule pointing at a specific column.** The payload carries `you_set`, the
   agent's own previous setpoint per zone, so the rule is checkable rather than aspirational.
   Without it the model reversed direction six times in six simulated hours.
5. **What a reason must contain**: that zone's own temperature and occupancy. One sentence
   pasted across five zones was the observed failure mode.

The state payload is a fixed-width table, not JSON: about 500 characters, floats to one
decimal, no repeated keys. It is sent once per decision, so its size is a running cost. JSON
would roughly triple it.

`get_state` stays exposed as a tool so the model can re-query, but state is injected into the
prompt so the common case costs one round trip instead of two.

## Log handling

EnergyPlus writes `eplusout.eso`, `.mtr`, `.mtd`, `.audit`, `.err` and an HTML table set. Tens
of megabytes per run. **None of it is ever put in a prompt.**

State comes from the EMS API by handle while the simulation runs, so log volume has no effect
on latency, token cost or correctness. This is also what makes a live loop possible at all: the
output files are not complete until the run ends.

Bulk data is written out of band. The 3360 timeseries rows are batched into SQLite once at end
of run rather than inserted 3360 times inside the callback.

Errors are surfaced rather than their volume. Severe and fatal messages are raised through
`issue_severe` and `stop_simulation` and recorded with severity and text. When a handle fails to
resolve, the run stops at the first opportunity naming the offending handles, rather than
retrying a wrong name 672 times and finishing with an empty trace and exit code 0.

## Module map

| Module | Responsibility |
|---|---|
| `runner.py` | The EnergyPlus callback, handle resolution, the write path, tracing |
| `agent.py` | Provider layer, prompt construction, degradation path |
| `mcp_server.py` | The two tools, the decision-time clamp, audit writes |
| `mcp_client.py` | Synchronous handle on an async SDK, usable from the callback |
| `safety.py` | The deterministic validator. Pure, no I/O. |
| `state.py` | The thread bridge. One singleton, one lock. |
| `db.py` | SQLite schema, migrations, audit and timeseries writes |
| `metrics.py` | Trace loading, summarisation, baseline comparison |
| `config.py` | Every tunable, read once |
| `dashboard.py` | The self-contained HTML report |
| `replay.py` | Re-render a finished run's loop from the audit trail |

## Measured characteristics

| | |
|---|---|
| 7-day baseline simulation | 0.83 s |
| Median callback | 0.0016 ms |
| MCP round trip | ~30 ms |
| Model latency, `gpt-oss-120b` | ~1.4 s |
| Model latency, `llama-3.3-70b` | ~0.99 s |
| Model latency, `gemini-flash-latest` | ~19.9 s |
| Energy reconciliation against EnergyPlus's own report | 0.09% |
