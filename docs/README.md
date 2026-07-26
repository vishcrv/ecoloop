# Documentation

Two sets, with different purposes.

## [`guide/`](guide/README.md) — how to use and extend the system

Maintained documentation. Start here.

| | |
|---|---|
| [Getting started](guide/01-getting-started.md) | Install and get a first verified run out |
| [CLI reference](guide/02-cli-reference.md) | Every command, every flag |
| [Configuration](guide/03-configuration.md) | Every variable, and the token budget that sets your cadence |
| [Architecture](guide/04-architecture.md) | How the loop works, threading, prompt design, log handling |
| [Safety and failure handling](guide/05-safety-and-failure.md) | The two clamps and the degradation path |
| [Data model](guide/06-data-model.md) | Schema, and queries worth having |
| [Results](guide/07-results.md) | The numbers, the methodology, and the limits of the claim |
| [Troubleshooting](guide/08-troubleshooting.md) | Every failure that actually happened |
| [Development](guide/09-development.md) | Tests, adding a provider, invariants to preserve |

## [`project/`](project/) — the working record

How the system got here. Useful for understanding decisions, not for operating anything.

| | |
|---|---|
| [Problem statement](project/problem-statement.md) | The hackathon brief, verbatim |
| [Requirements](project/requirements.md) | Scope, tier decisions, what was deliberately cut |
| [Implementation plan](project/implementation-plan.md) | Phase plan with exit criteria |
| [Phase record](project/phase-record.md) | Measured results per phase, and the design rationale behind the odd parts |
| [Hardening log](project/phase-2.5-hardening.md) | Deep-scan findings, with investigation and fix prompts |
| [Demo script](project/demo-script.md) | Video narration and the exact commands |
| [Phase 0 report](project/phase0_report.json) | Raw timing output from the first bridge test |

## Elsewhere

- [`../spec.md`](../spec.md) — system specification and schema
- [`../README.md`](../README.md) — project overview and headline result
