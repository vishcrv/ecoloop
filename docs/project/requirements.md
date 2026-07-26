# Eco-Loop Building Agents — Requirements

Honeywell Hackathon · Physical AI PoC: EnergyPlus + OSS LLM closed-loop building control

---

## 1. Objective

Build a live, closed-loop pipeline where an OSS LLM reads real-time state from a running
EnergyPlus simulation via MCP tools, reasons against comfort/energy/carbon/peak-demand
targets, and writes setpoints back into the same running simulation — with a locked-in
rule-based baseline to prove % kWh savings without breaching comfort bounds.

**Time budget: 24–48 hours, solo/small team.** Every requirement below is scoped to that,
not to what would be ideal with two weeks.

---

## 2. Scope decision — the "core seven"

Not building all 10 layers from the original brainstorm. Priority order, each gated on the
previous one holding:

| Tier | Layers | Rationale |
|---|---|---|
| **0 — prerequisite** | Live EMS loop proof, 1 sensor → 1 hardcoded setpoint, multi-day run, no LLM yet | Times the actual unknown. This number, not a difficulty label, sets the real schedule. |
| **1 — mandatory** | 1 (core supervisor loop), 2 (safety-gated clamp), 3 (audit trail) | Non-negotiable. Directly load-bearing for 30% robustness + 20% comfort + 10% docs. |
| **2 — build if core holds** | 5 (carbon-aware shifting), 7 (fault watchdog) | Both answer language written directly into the problem statement. Neither adds latency to the per-timestep hot path. |
| **3 — only with time left** | 4 (multi-agent debate, scoped to fire periodically, not every timestep), 6 (occupancy/weather pre-conditioning) | Nice-to-have for the 15% agentic-autonomy score; each is a real latency/cost tax if built naively. |
| **Explicitly out** | 8 (reflective memory/RAG), 9 (LLM lookahead/MPC), 10 (swarm) | 80%-done-with-two-hours-left risk. Keep 9 and 10 as "future work" slide bullets — free ambition credit, zero crash risk. |

**Two textual gaps to close regardless of tier reached** (missed by the original 10-layer plan,
caught on council review):

1. **Peak demand thresholds** — the problem statement names this alongside comfort and
   carbon intensity as something the LLM must reason against. Nothing in layers 1–10 covers
   it except layer 10 (explicitly not building). Fold a peak-demand signal into the same feed
   already being built for layer 5.
2. **"Extract runtime errors… without human code modification"** — this is EnergyPlus/IDF-level
   self-correction (bad syntax, convergence failures, fatal errors), not sensor/actuator faults.
   Distinct from layer 7. Give the LLM a narrow tool for parsing and reacting to EnergyPlus
   error/warning output.

---

## 3. Functional requirements

### FR-1 — Core supervisor loop (Tier 1)
- Every EMS timestep, an MCP `get_state` tool returns a JSON snapshot: zone temp, CO2, PMV,
  energy draw, occupancy, current targets.
- The LLM reasons once per snapshot and calls `set_setpoint(zone, value)`.
- System prompt encodes hard comfort bounds as instructions (not just hope).

### FR-2 — Safety-gated control (Tier 1)
- Every LLM-proposed setpoint passes a deterministic Python validator before being written to
  EnergyPlus: reject or clamp if outside `[min, max]` comfort/safety bounds.
- The validator runs even if the LLM call fails, times out, or returns malformed output —
  loop must degrade to a safe default, never to "no write happened silently."

### FR-3 — Explainable audit trail (Tier 1)
- Every action logged as `{timestamp, zone, old_setpoint, new_setpoint, reason, energy_delta,
  comfort_delta}` to SQLite.
- `reason` is a required one-line natural-language field from the LLM's tool call, not
  reconstructed after the fact.
- Log feeds the dashboard directly — no separate reporting pipeline.

### FR-4 — Carbon-aware + peak-demand-aware shifting (Tier 2)
- A carbon-intensity signal (Electricity Maps API if venue has internet, else a mocked
  day/night curve) and a peak-demand-threshold signal are both added to the `get_state`
  payload.
- Prompt instructs the LLM to prefer shifting precool/preheat into low-carbon, sub-peak
  windows even when it isn't the cheapest kWh moment.

### FR-5 — Fault/anomaly watchdog (Tier 2)
- Rolling window (last N timesteps) tracked per zone. If actuator changed but zone temp shows
  no response for N timesteps, flag as anomalous.
- On flag: zone automatically falls back to rule-based control, logged as a distinct event
  type, and excluded from that zone's "AI-driven" savings claim for the remainder of the run.

### FR-6 — EnergyPlus-level self-correction tool
- A narrow MCP tool (e.g. `parse_eplus_errors`) that reads the `.err` file / stdout after a
  run or reload, extracts fatal errors/warnings, and lets the LLM propose an IDF-level fix
  (e.g. a bad field value) — applied without a human editing the file by hand.
- Scope this tight: syntax/field-level fixes only, not open-ended IDF rewriting.

### FR-7 — Multi-agent debate (Tier 3, conditional)
- Comfort-agent / energy-agent / arbiter, 3 sequential LLM calls, fires only on flagged or
  periodically-sampled timesteps (e.g. every Nth, or when a comfort/energy tradeoff exceeds a
  threshold) — never on every timestep. This is a latency/cost control, not optional polish.

### FR-8 — Occupancy/weather pre-conditioning (Tier 3, conditional)
- Secondary forecaster tool predicts next-2-hour occupancy (from schedule) + outdoor temp
  trend; control agent may pre-cool/pre-heat using thermal mass ahead of arrivals.

---

## 4. Non-functional requirements

- **Robustness (maps to 30% of score):** the loop must run across an extended simulated
  horizon (multi-day, per the Tier-0 prerequisite run) without crashing, even under malformed
  LLM output, API timeouts, or a stuck sensor.
- **Comfort boundaries (20%):** FR-2's clamp is the hard guarantee; PMV/temp bounds are never
  violated by an AI action, only ever by a flagged, logged fallback.
- **Latency:** per-timestep LLM round-trip must not stall the simulation clock past a defined
  budget (set this number after the Tier-0 timing run — don't guess it up front). Tier-3
  features are explicitly latency-gated for this reason.
- **Reproducibility:** baseline run and AI-driven run must use identical IDF/weather/occupancy
  inputs, differing only in control source.

---

## 5. Baseline methodology (must be defined before any savings claim)

- Baseline = a rule-based/scheduled control run — matching the "traditional BMS" language in
  the problem's background section — on the **same** base IDF, weather file, and occupancy
  schedule as the AI-driven run.
- Locked in during Tier 1, alongside FR-1–FR-3, not bolted on after the fact. Deliverable #3's
  % kWh reduction claim is only as credible as this baseline is identical-inputs.

---

## 6. Architecture & tech stack

| Layer | Choice | Why |
|---|---|---|
| Architecture | **Monolith**, single Python process | Solo/small team, low ops tolerance, one log stream to debug live during the demo. |
| Simulation bridge | **EnergyPlus** via `pyenergyplus` real-time EMS API (preferred) or `eppy`/BCVTB if the real-time API proves too fragile in Tier 0 | Only path that supports read/write *while the sim is running* — confirmed as genuinely novel engineering, not a solved problem (existing OSS MCP servers for E+ operate pre/post-run, not mid-run). |
| Protocol | **MCP server via the official `mcp` Python SDK (FastMCP)** | Problem statement names MCP explicitly; don't hand-roll a tool-calling shim. |
| LLM | Hosted OSS model with reliable function-calling (e.g. Llama 3.1 / Qwen2.5 via Groq or Together) as primary; **Ollama-local as fallback** for venue-no-internet demo safety | Function-calling reliability under time pressure > "purity" of fully local. |
| Logging/data | **SQLite** | Zero setup, file-based, matches FR-3 exactly, no reason to add Postgres at this scale. |
| Dashboard | **Streamlit** reading the SQLite log | Fastest path to charts + savings comparison; you need a dashboard, not a product. |
| Infra | Local venv + EnergyPlus binary on the demo machine; Docker only for judge reproducibility, not scaling | No hosting requirement — this is a recorded/live demo, not a deployed service. |

**What would flip this:** hosting the dashboard for judges to hit remotely, or actually
building layer 10 (swarm/multi-instance) — neither is in scope here.

---

## 7. Deliverables checklist (from problem statement)

- [ ] GitHub repo, unified Python codebase (EnergyPlus wrapper + agent orchestration + MCP bus)
- [ ] Base baseline `.idf` + runtime-modified `.idf` versions
- [ ] Quantitative savings dashboard (Streamlit) — baseline vs AI-driven, % kWh reduction,
      comfort-boundary compliance
- [ ] System Architecture Document (Markdown) — tool-calling architecture, prompt strategy,
      latency management, log-handling approach
- [ ] ≤3-minute PoC demo video — live data flow E+ → LLM → E+ visibly shown
- [ ] Slide deck (per provided template)
- [ ] All submission files as PDF/ZIP per portal rules

---

## 8. Build order (hour-by-hour skeleton — fill in real numbers after Tier 0)

1. **Tier 0:** live EMS loop, 1 sensor → 1 hardcoded setpoint, multi-day run. *Time this.*
2. **Tier 1:** FR-1 → FR-2 → FR-3, validated end-to-end on the real demo building/weather file,
   baseline run locked in alongside it (Section 5).
3. **Tier 2, if Tier 1 holds with time to spare:** FR-4, FR-5, plus the two gap-closers (FR-4's
   peak-demand fold-in, FR-6).
4. **Tier 3, only with real time left:** FR-7 (rate-limited), FR-8.
5. **Always, regardless of how far the build got:** dashboard, architecture doc, video, deck —
   these are not "leftover time" tasks, budget real hours for them explicitly.

---

## 9. Open questions to resolve before/at Tier 0

- Does the venue have reliable internet for a hosted OSS LLM API, or must the whole loop
  assume local-only (Ollama)?
- What's the actual per-timestep latency budget once Tier 0's real EMS round-trip time is
  known — this number gates whether Tier 3 is even attempted.
- Exact comfort/PMV bounds and peak-demand threshold values to hardcode into the safety
  validator (FR-2) and prompt (FR-1) — pull from the demo building's real occupancy profile,
  don't leave them as placeholders.
