# Eco-Loop documentation

Operator and developer documentation for Eco-Loop, a closed-loop supervisory controller that
lets a language model read live state from a running EnergyPlus simulation and write thermostat
setpoints back into that same running simulation.

This folder is the maintained documentation set. [`../project/`](../project/) holds the working
record: the original problem statement, requirements, phase plans, and the hardening log. Read
`guide/` to use or extend the system; read `project/` to understand how it got here.

## Start here

| If you want to | Read |
|---|---|
| Install it and get a first run out | [01 Getting started](01-getting-started.md) |
| Know what every command does | [02 CLI reference](02-cli-reference.md) |
| Change comfort bounds, models, cadence | [03 Configuration](03-configuration.md) |
| Understand how the loop actually works | [04 Architecture](04-architecture.md) |
| Know what happens when the model misbehaves | [05 Safety and failure handling](05-safety-and-failure.md) |
| Query the audit trail | [06 Data model](06-data-model.md) |
| See the measured savings and how they were measured | [07 Results](07-results.md) |
| Fix something that broke | [08 Troubleshooting](08-troubleshooting.md) |
| Run the tests or add a provider | [09 Development](09-development.md) |

## What this is in one paragraph

EnergyPlus runs a five-zone office building. At the end of every zone timestep it calls into
Python with the simulation clock stopped. Eco-Loop reads zone temperatures, occupancy, outdoor
conditions and meters, publishes them over MCP, and on a supervisory cadence asks a language
model what the setpoints should be. The model answers with tool calls that must carry a written
reason. Every proposal passes a deterministic validator before it reaches the building, and the
EnergyPlus thread performs the actual actuator write. A baseline run with identical inputs and
no writes provides the comparison. Everything is logged to SQLite.

## The claim, and its evidence

Over seven simulated days in Chicago July, against a byte-identical baseline:

| | baseline | AI | change |
|---|---|---|---|
| Total building electricity | 920.23 kWh | 889.46 kWh | -3.34% |
| HVAC electricity | 233.85 kWh | 203.08 kWh | -13.16% |
| Peak demand | 18.333 kW | 17.423 kW | -4.96% |
| Comfort violations (occupied) | 0 | 2 | +0.01 degree-hours |

Reproduce with `python main.py metrics runs/ai_7day --against runs/baseline`. Both traces are
committed. [Results](07-results.md) states the methodology, the limits of the claim, and the
fixed-rule ceiling it should be judged against.
