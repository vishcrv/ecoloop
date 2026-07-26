# Demo video script

Three minutes maximum. Five commands, one continuous screen recording, voiceover added after.

Read the **Say this** blocks aloud. They are timed to the length each command takes, at a
normal speaking pace. Do not rush to fit; if you run long, cut the intro, not the loop.

---

## Before you start

Open Windows Terminal in the project folder. `Ctrl` + scroll up until the text is large.
Run `cls`. Start OBS with Display Capture on your monitor.

---

## 0. Intro (10 seconds, before you type anything)

> **Say this:**
>
> "Eco-Loop puts a language model inside a running building simulation. It reads live state
> from EnergyPlus over MCP, and writes thermostat setpoints back into the same simulation
> while it runs. Here it is end to end."

---

## 1. The baseline (about 10 seconds)

```powershell
.venv\Scripts\python.exe main.py run --mode baseline --out runs/demo_baseline
```

Wait 5 seconds on the JSON output.

> **Say this:**
>
> "First, the baseline. Seven simulated days of a five-zone office in Chicago July, running on
> its own schedules, in under a second. Same building, same weather, same schedules as the AI
> run. The only difference is that this one never writes a setpoint. Nine hundred and twenty
> kilowatt-hours, zero comfort violations. That is the number to beat."

---

## 2. The closed loop (34 seconds, the main event)

```powershell
.venv\Scripts\python.exe main.py replay 14 --baseline-run-id 7 --speed 2 --limit 6
```

Do not touch anything. Let it run to the end.

> **Say this:**
>
> "This is the finished seven-day run, replayed from its audit trail so you can read it. Every
> value on screen was recorded live.
>
> The block at the top is what EnergyPlus hands the model each cycle. Five zones, their
> temperature, how many people are in them, the current setpoints, and what the model itself
> set last time.
>
> The model answers with a tool call. A zone setpoint, and a reason. That reason is required.
> The database column is NOT NULL, so an action the model cannot justify in one line is never
> written at all.
>
> Then the value passes a deterministic validator and reaches the plant. Watch the next cycle:
> that zone now reads twenty-five degrees where the others still read the schedule's
> twenty-nine point four. EnergyPlus is handing us back the model's own decision as live
> state. That is the loop closing."

---

## 3. The audit trail (about 12 seconds)

```powershell
.venv\Scripts\python.exe main.py actions 14 --limit 8
```

Wait 8 seconds on the table.

> **Say this:**
>
> "Every decision is on disk. What the model asked for, what the building actually received,
> whether the validator had to change it, and why. Explainability is enforced by the schema,
> not by hoping the prompt is obeyed."

---

## 4. The savings (about 30 seconds)

```powershell
start runs\ai_7day\dashboard.html
```

Hold 5 seconds on the four numbers at the top. Scroll slowly through the charts for 20
seconds. Click back to the terminal.

> **Say this:**
>
> "Against that baseline: three point three percent off total building electricity, thirteen
> point two percent off HVAC, and almost a kilowatt off peak demand. Eighty-five decisions,
> zero agent failures, and zero clamps. The safety layer was armed for the whole week and
> never once had to act.
>
> Two comfort violations, both two hundredths of a degree below the floor for a single
> timestep. The baseline holds zero, so that saving cost a hair of comfort, and we report it
> rather than round it away."

---

## 5. Failure handling (about 30 seconds)

```powershell
.venv\Scripts\python.exe tests\test_degradation.py
```

Wait 5 seconds on `all degradation checks passed`.

> **Say this:**
>
> "Last, what happens when the model misbehaves. These are injected failures: the provider
> down, a timeout, an empty response, a setpoint proposed outside the safe envelope, an action
> with no reason attached. Every one falls back to a safe setpoint and the simulation keeps
> running. Three failures in a row and it hands control back to fixed rules for the rest of
> the week, and says so in the log.
>
> Live closed-loop control of a running building simulation, an open-source model, and a
> savings number we can defend."

---

## If you overrun three minutes

Cut in this order:

1. The intro (section 0)
2. The second half of section 5, from "Three failures in a row"
3. The scrolling in section 4, down to the four headline numbers only

Never cut section 2. It is the only part that shows the thing the brief actually asks for.

---

## Numbers, so you do not misquote them

| | |
|---|---|
| Baseline | 920.23 kWh, 233.85 kWh HVAC, 0 violations |
| AI run | 889.46 kWh, 203.08 kWh HVAC, 2 violations |
| Saving | 3.34% total, 13.16% HVAC, peak 18.33 → 17.42 kW |
| Run | 85 decisions, 0 failures, 0 clamps, 0 reversals, no degradation |
| Model | `openai/gpt-oss-120b` via Groq, 2-hour supervisory cadence |
