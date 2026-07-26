# Eco-Loop Building Agents

Closed-loop building control: EnergyPlus streams live state to an OSS LLM over MCP, the LLM
writes setpoints back into the *same running simulation*, with a deterministic safety clamp and
a rule-based baseline to prove % kWh savings without breaching comfort bounds.

Honeywell hackathon PoC. See `docs/implementation-plan.md` for the phase plan,
`docs/requirements.md` for scope, `spec.md` for the system shape.

## Status

Phase 1 — baseline locked in (920.23 kWh, 0 comfort violations), metrics harness verified.
See `docs/architecture.md` for measured results.

## Quickstart

```bash
python -m venv .venv && .venv/Scripts/pip install -r requirements.txt
cp .env.example .env        # then set EPLUS_INSTALL_PATH
.venv/Scripts/python main.py run --mode baseline --out runs/baseline
.venv/Scripts/python main.py metrics runs/baseline
```

EnergyPlus is not a pip package — install it (or unzip the release build) and point
`EPLUS_INSTALL_PATH` at the folder containing `pyenergyplus/`.
